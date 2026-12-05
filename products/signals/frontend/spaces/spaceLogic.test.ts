import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type PaginatedSpaceListApi,
    type PatchedSpaceUpdateApi,
    type SpaceApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { SPACE_GOALS_WRITE_KEY, spaceLogic } from './spaceLogic'
import { spacesListLogic } from './spacesListLogic'
import type { SpaceSection } from './spaceTypes'
import { inboxSpaceUrl } from './spaceUrls'

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'
const COLLECTION_UUID = '22222222-2222-4222-8222-222222222222'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID,
        name: 'Checkout',
        description: 'Cart, payments, and receipts.',
        collection_id: COLLECTION_UUID,
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-1',
        goals: [],
        counts: { open_reports: 4, scouts: 2, open_specs: 1 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-04T15:00:00Z',
        ...overrides,
    }
}

describe('spaceLogic', () => {
    let logic: ReturnType<typeof spaceLogic.build> | null = null
    let listLogic: ReturnType<typeof spacesListLogic.build> | null = null

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        logic?.unmount()
        listLogic?.unmount()
        logic = null
        listLogic = null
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
    ])('sends no retrieve request when %s', async (_label, flags) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace()]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], flags)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.space).toBeNull()
    })

    it('sends no retrieve request when spaceId is not a UUID', async () => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace()]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceLogic({ spaceId: 'setup' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.space).toBeNull()
    })

    it('stays in loading state when team id is not known yet, then loads once the team arrives', async () => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    requests += 1
                    return [200, makeSpace()]
                },
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess(null)
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toBe(0)
        expect(logic.values.spaceResolving).toBe(true)
        expect(logic.values.space).toBeNull()

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess']).toFinishAllListeners()

        expect(requests).toBe(1)
        expect(logic.values.spaceResolving).toBe(false)
        expect(logic.values.space?.id).toBe(SPACE_UUID)
    })

    it.each<[string, SpaceSection]>([
        [inboxSpaceUrl(SPACE_UUID), 'overview'],
        [inboxSpaceUrl(SPACE_UUID, 'reports'), 'reports'],
        [inboxSpaceUrl(SPACE_UUID, 'scouts'), 'scouts'],
        [inboxSpaceUrl(SPACE_UUID, 'specs'), 'specs'],
        [inboxSpaceUrl(SPACE_UUID, 'context'), 'context'],
    ])('derives activeSection %s -> %s from the URL', async (url, expectedSection) => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(url)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

        expect(logic.values.activeSection).toBe(expectedSection)
    })

    it('renames the space via PATCH spaces/{id}/ and keeps the new name even if a slow list GET finishes later', async () => {
        const initial = makeSpace()
        const renamed = makeSpace({ name: 'Billing & Checkout', collection_path: 'Billing & Checkout' })
        let receivedBody: PatchedSpaceUpdateApi | null = null
        let resolveStaleList!: (value: PaginatedSpaceListApi) => void
        const staleListPromise = new Promise<PaginatedSpaceListApi>((resolve) => {
            resolveStaleList = resolve
        })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': async () => [200, await staleListPromise],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, initial],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/': async ({ request }) => {
                    receivedBody = (await request.json()) as PatchedSpaceUpdateApi
                    return [200, renamed]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        listLogic = spacesListLogic()
        listLogic.mount()
        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

        logic.actions.startEditingName()
        logic.actions.setNameDraft('Billing & Checkout')
        logic.actions.saveName()

        await expectLogic(logic).toDispatchActions(['renameSucceeded'])

        expect(receivedBody).toEqual({ name: 'Billing & Checkout' })
        expect(logic.values.space).toEqual(renamed)
        expect(logic.values.editingName).toBe(false)
        expect(logic.values.nameError).toBeNull()

        resolveStaleList({ count: 1, next: null, previous: null, results: [initial] })
        await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess']).toFinishAllListeners()

        expect(listLogic.values.spaces).toEqual([renamed])
    })

    it.each([
        [
            '400 reserved or invalid name',
            400,
            {
                type: 'validation_error',
                code: 'invalid_input',
                detail: '“Users” is a reserved name. Choose another name.',
                attr: 'name',
            },
            '“Users” is a reserved name. Choose another name.',
        ],
        [
            '409 folder_exists',
            409,
            {
                type: 'conflict',
                code: 'folder_exists',
                detail: 'A collection with this name already exists.',
                attr: null,
            },
            'A collection with this name already exists.',
        ],
    ])('surfaces %s on rename and stays in editing mode', async (_label, status, body, expectedMessage) => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [200, makeSpace()],
            },
            patch: {
                '/api/projects/:team_id/signals/spaces/:id/': () => [status, body],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

        logic.actions.startEditingName()
        logic.actions.setNameDraft('Users')
        logic.actions.saveName()

        await expectLogic(logic).toDispatchActions(['renameFailed']).toFinishAllListeners()

        expect(logic.values.editingName).toBe(true)
        expect(logic.values.savingName).toBe(false)
        expect(logic.values.nameError).toBe(expectedMessage)
    })

    it('keeps the rename draft when a background loadSpace succeeds while editing', async () => {
        const initial = makeSpace({ name: 'Checkout' })
        const refreshed = makeSpace({ name: 'Checkout', counts: { open_reports: 5, scouts: 2, open_specs: 2 } })
        let calls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    calls += 1
                    return [200, calls === 1 ? initial : refreshed]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

        logic.actions.startEditingName()
        logic.actions.setNameDraft('Checkout & Billing')
        logic.actions.loadSpace()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess']).toFinishAllListeners()

        expect(logic.values.editingName).toBe(true)
        expect(logic.values.nameDraft).toBe('Checkout & Billing')
        expect(logic.values.space?.counts.open_reports).toBe(5)
    })

    it('drops a superseded loadSpace rejection without overwriting fresh space state', async () => {
        let rejectFirst!: (response: [number, Record<string, any>]) => void
        const firstRead = new Promise<[number, Record<string, any>]>((resolve) => {
            rejectFirst = resolve
        })
        let calls = 0

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    calls += 1
                    return calls === 1 ? firstRead : [200, makeSpace({ name: 'Fresh space' })]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        logic = spaceLogic({ spaceId: SPACE_UUID })
        logic.mount()
        logic.actions.loadSpace()
        await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

        expect(logic.values.space?.name).toBe('Fresh space')
        expect(logic.values.spaceUnavailable).toBe(false)

        rejectFirst([403, { detail: 'Forbidden' }])
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.space?.name).toBe('Fresh space')
        expect(logic.values.spaceUnavailable).toBe(false)
        expect(logic.values.spaceErrorStatus).toBeNull()
    })

    it('records the failing status on loadSpace failure without firing the global loader toast, and settles readback write keys', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error').mockReturnValue('')
        let calls = 0
        try {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () => {
                        calls += 1
                        if (calls === 1) {
                            return [200, makeSpace()]
                        }
                        return [500, { detail: 'Server error' }]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            logic = spaceLogic({ spaceId: SPACE_UUID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadSpaceSuccess'])

            logic.actions.markWriteStarted(SPACE_GOALS_WRITE_KEY)
            expect(logic.values.inFlightWrites[SPACE_GOALS_WRITE_KEY]).toBe(true)

            logic.actions.loadSpace({ settleWriteKey: SPACE_GOALS_WRITE_KEY })
            await expectLogic(logic).toDispatchActions(['loadSpaceFailure', 'markWriteSettled']).toFinishAllListeners()

            expect(logic.values.spaceUnavailable).toBe(true)
            expect(logic.values.spaceErrorStatus).toBe(500)
            expect(logic.values.inFlightWrites[SPACE_GOALS_WRITE_KEY]).toBeUndefined()
            expect(toastSpy).not.toHaveBeenCalled()
        } finally {
            toastSpy.mockRestore()
        }
    })
})
