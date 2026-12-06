import { MOCK_DEFAULT_TEAM } from '~/lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import type { FileSystemApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type SpaceApi,
    type SpaceCreateApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { createSpaceLogic } from './createSpaceLogic'
import { spacesListLogic } from './spacesListLogic'

const SPACE_UUID_1 = '11111111-1111-4111-8111-111111111111'
const SPACE_UUID_2 = '22222222-2222-4222-8222-222222222222'
const SPACE_UUID_3 = '33333333-3333-4333-8333-333333333333'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

function makeFolder(overrides: Partial<FileSystemApi>): FileSystemApi {
    return {
        id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        path: 'Checkout',
        depth: 1,
        type: 'folder',
        ref: null,
        href: null,
        meta: {},
        shortcut: false,
        created_at: '2026-12-01T10:00:00Z',
        created_by: null,
        last_viewed_at: null,
        user_access_level: 'editor',
        ...overrides,
    }
}

function makeSpace(overrides: Partial<SpaceApi> = {}): SpaceApi {
    return {
        id: SPACE_UUID_1,
        name: 'Checkout',
        description: 'Payment flow',
        collection_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
        collection_path: 'Checkout',
        context_notebook_short_id: 'nb-1',
        goals: [],
        counts: { open_reports: 0, scouts: 0, open_specs: 0 },
        created_by: null,
        created_at: '2026-12-01T10:00:00Z',
        updated_at: '2026-12-01T10:00:00Z',
        ...overrides,
    }
}

describe('createSpaceLogic', () => {
    let logic: ReturnType<typeof createSpaceLogic.build> | null = null
    let listLogic: ReturnType<typeof spacesListLogic.build> | null = null

    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
    })

    afterEach(() => {
        logic?.unmount()
        listLogic?.unmount()
        logic = null
        listLogic = null
    })

    it('pages through all folders and all spaces pages to find adoptable top-level collections', async () => {
        const spacePage1 = makeSpace({ id: SPACE_UUID_1, name: 'Billing', collection_id: 'folder-taken-1' })
        const spacePage2 = makeSpace({ id: SPACE_UUID_2, name: 'Growth', collection_id: 'folder-taken-2' })
        const fileSystemRequests: Array<{ offset: string | null; depth: string | null }> = []

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': ({ request }) => {
                    const offset = new URL(request.url).searchParams.get('offset')
                    if (!offset) {
                        return [
                            200,
                            {
                                count: 2,
                                next: 'http://localhost/api/projects/997/signals/spaces/?limit=1&offset=1',
                                previous: null,
                                results: [spacePage1],
                            },
                        ]
                    }
                    return [200, { count: 2, next: null, previous: null, results: [spacePage2] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': ({ request }) => {
                    const url = new URL(request.url)
                    const offset = url.searchParams.get('offset')
                    fileSystemRequests.push({ offset, depth: url.searchParams.get('depth') })
                    if (!offset) {
                        return [
                            200,
                            {
                                count: 8,
                                next: 'http://localhost/api/projects/997/file_system/?type=folder&limit=1000&offset=3',
                                previous: null,
                                results: [
                                    makeFolder({ id: 'folder-nested-1', path: 'Alpha/Sub1', depth: 2 }),
                                    makeFolder({ id: 'folder-nested-2', path: 'Alpha/Sub2', depth: 2 }),
                                    makeFolder({ id: 'folder-taken-1', path: 'Billing', depth: 1 }),
                                ],
                            },
                        ]
                    }
                    return [
                        200,
                        {
                            count: 8,
                            next: null,
                            previous: null,
                            results: [
                                makeFolder({ id: 'folder-unfiled', path: 'Unfiled', depth: 1 }),
                                makeFolder({ id: 'folder-users', path: 'Users', depth: 1 }),
                                makeFolder({ id: 'folder-taken-2', path: 'Growth', depth: 1 }),
                                makeFolder({ id: 'folder-shortcut', path: 'Shortcut', depth: 1, shortcut: true }),
                                makeFolder({ id: 'folder-mobile', path: 'Mobile app', depth: 1 }),
                            ],
                        },
                    ]
                },
            },
        })

        listLogic = spacesListLogic()
        listLogic.mount()
        logic = createSpaceLogic()
        logic.mount()
        await expectLogic(listLogic).toDispatchActions(['loadSpacesSuccess'])

        logic.actions.openDialog('header')
        await expectLogic(logic).toDispatchActions(['loadCollectionsSuccess']).toFinishAllListeners()

        expect(fileSystemRequests).toEqual([
            { offset: null, depth: null },
            { offset: '3', depth: null },
        ])
        expect(logic.values.adoptableCollections.map((entry) => entry.id)).toEqual(['folder-mobile'])
    })

    it('keeps collections pending while team id is unresolved and loads them once the team arrives', async () => {
        let folderRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': () => {
                    folderRequests += 1
                    return [
                        200,
                        {
                            count: 1,
                            next: null,
                            previous: null,
                            results: [makeFolder({ id: 'folder-mobile', path: 'Mobile app' })],
                        },
                    ]
                },
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess(null)

        logic = createSpaceLogic()
        logic.mount()
        logic.actions.openDialog('header')
        await expectLogic(logic).toFinishAllListeners()

        expect(folderRequests).toBe(0)
        expect(logic.values.collectionsPending).toBe(true)

        teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
        await expectLogic(logic).toDispatchActions(['loadCollectionsSuccess']).toFinishAllListeners()

        expect(folderRequests).toBe(1)
        expect(logic.values.collectionsPending).toBe(false)
        expect(logic.values.adoptableCollections.map((entry) => entry.id)).toEqual(['folder-mobile'])
    })

    it('creates a space with a new collection and navigates to it', async () => {
        let receivedBody: SpaceCreateApi | null = null
        const created = makeSpace({ id: SPACE_UUID_2, name: 'Mobile app', description: 'iOS and Android' })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/': async ({ request }) => {
                    receivedBody = (await request.json()) as SpaceCreateApi
                    return [201, created]
                },
            },
        })

        logic = createSpaceLogic()
        logic.mount()
        logic.actions.openDialog('header')
        logic.actions.setName('Mobile app')
        logic.actions.setDescription('iOS and Android')
        logic.actions.submitCreateSpace()

        await expectLogic(logic).toDispatchActions(['createSpaceSucceeded']).toFinishAllListeners()

        expect(receivedBody).toEqual({ name: 'Mobile app', description: 'iOS and Android' })
        expect(logic.values.isOpen).toBe(false)
        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID_2}`)).toBe(true)
    })

    it('creates a space by adopting an existing collection', async () => {
        let receivedBody: SpaceCreateApi | null = null
        const created = makeSpace({ id: SPACE_UUID_3, name: 'Website', collection_id: 'folder-web' })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/file_system/': () => [
                    200,
                    {
                        count: 1,
                        next: null,
                        previous: null,
                        results: [makeFolder({ id: 'folder-web', path: 'Website' })],
                    },
                ],
            },
            post: {
                '/api/projects/:team_id/signals/spaces/': async ({ request }) => {
                    receivedBody = (await request.json()) as SpaceCreateApi
                    return [201, created]
                },
            },
        })

        logic = createSpaceLogic()
        logic.mount()
        logic.actions.openDialog('header')
        logic.actions.setMode('existing')
        logic.actions.setSelectedCollectionId('folder-web')
        logic.actions.setDescription('Marketing pages')
        logic.actions.submitCreateSpace()

        await expectLogic(logic).toDispatchActions(['createSpaceSucceeded']).toFinishAllListeners()

        expect(receivedBody).toEqual({ collection_id: 'folder-web', description: 'Marketing pages' })
        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID_3}`)).toBe(true)
    })

    it.each([
        [
            '400 reserved or invalid name',
            400,
            {
                type: 'validation_error',
                code: 'invalid_input',
                detail: '“Unfiled” is a reserved name. Choose another name.',
                attr: 'name',
            },
            '“Unfiled” is a reserved name. Choose another name.',
        ],
        [
            '409 folder_exists',
            409,
            {
                type: 'conflict',
                code: 'folder_exists',
                detail: 'A folder with this name already exists.',
                attr: null,
            },
            'A folder with this name already exists.',
        ],
    ])(
        'surfaces %s next to the name field and keeps the dialog open',
        async (_label, status, body, expectedMessage) => {
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                    '/api/projects/:team_id/signals/spaces/setup/': () => [
                        200,
                        { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                    ],
                    '/api/projects/:team_id/file_system/': () => [
                        200,
                        { count: 0, next: null, previous: null, results: [] },
                    ],
                },
                post: {
                    '/api/projects/:team_id/signals/spaces/': () => [status, body],
                },
            })

            logic = createSpaceLogic()
            logic.mount()
            logic.actions.openDialog('header')
            logic.actions.setName('Unfiled')
            logic.actions.submitCreateSpace()

            await expectLogic(logic).toDispatchActions(['createSpaceFailed']).toFinishAllListeners()

            expect(logic.values.isOpen).toBe(true)
            expect(logic.values.submitting).toBe(false)
            expect(logic.values.nameError).toBe(expectedMessage)
        }
    )
})
