import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { BoardListItemApi } from 'products/dashboards/frontend/generated/api.schemas'

import { boardListSceneLogic } from './boardListSceneLogic'

const summary = (uid: string): BoardListItemApi => ({
    id: `00000000-0000-0000-0000-00000000000${uid}`,
    uid,
    title: `Board ${uid}`,
    tags: [],
    folder: '',
    version: 1,
    managed_by: 'native',
    template_id: null,
    template_version: null,
    created_at: '2026-01-01T00:00:00Z',
    created_by_id: null,
    last_modified_at: `2026-01-0${uid}T00:00:00Z`,
    last_modified_by_id: null,
    user_access_level: null,
    created_by: null,
    last_viewed_at: null,
})

describe('boardListSceneLogic', () => {
    let deleted: string[]
    let deleteStatus: number
    let requests: URLSearchParams[]
    let pages: Record<string, [number, BoardListItemApi[]] | 'fail'>
    let logic: ReturnType<typeof boardListSceneLogic.build>

    async function mountAt(path: string): Promise<void> {
        router.actions.push(path)
        logic = boardListSceneLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(async () => {
        deleted = []
        deleteStatus = 204
        requests = []
        pages = { '0': [2, [summary('2'), summary('1')]] }
        initKeaTests()
        useMocks({
            get: {
                '/api/projects/:team_id/dashboard_v2/boards/': ({ request }) => {
                    const params = new URL(request.url).searchParams
                    requests.push(params)
                    const page = pages[params.get('offset') ?? '0']
                    if (page === 'fail') {
                        return [500, {}]
                    }
                    return [200, { count: page[0], results: page[1] }]
                },
            },
            delete: {
                '/api/projects/:team_id/dashboard_v2/boards/:uid/': ({ params }) => {
                    deleted.push(params.uid as string)
                    return [deleteStatus, {}]
                },
            },
        })
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        { status: 204, expectedUids: ['2'] },
        { status: 500, expectedUids: ['2', '1'] },
    ])(
        'hides a deleted board, and shows it again when the delete fails ($status)',
        async ({ status, expectedUids }) => {
            deleteStatus = status
            await mountAt(urls.dashboardsV2())
            logic.actions.deleteBoard(summary('1'))
            expect(logic.values.boards.map((board) => board.uid)).toEqual(['2'])

            await expectLogic(logic).toFinishAllListeners()

            expect(deleted).toEqual(['1'])
            expect(logic.values.boards.map((board) => board.uid)).toEqual(expectedUids)
        }
    )

    it('sends one delete when the board is deleted twice in a row', async () => {
        await mountAt(urls.dashboardsV2())
        logic.actions.deleteBoard(summary('1'))
        logic.actions.deleteBoard(summary('1'))

        await expectLogic(logic).toFinishAllListeners()

        expect(deleted).toEqual(['1'])
        expect(logic.values.boards.map((board) => board.uid)).toEqual(['2'])
    })

    it('loads the next page from the loaded length and skips boards already shown', async () => {
        // A board deleted elsewhere shifted the next page up by one, so it repeats board 1.
        pages = { '0': [3, [summary('2'), summary('1')]], '2': [3, [summary('1'), summary('3')]] }
        await mountAt(urls.dashboardsV2())

        logic.actions.loadMoreBoards()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.map((params) => params.get('offset'))).toEqual(['0', '2'])
        expect(logic.values.boards.map((board) => board.uid)).toEqual(['2', '1', '3'])
    })

    it('stops loading more pages once one fails', async () => {
        pages = { '0': [3, [summary('2'), summary('1')]], '2': 'fail' }
        await mountAt(urls.dashboardsV2())
        expect(logic.values.hasMoreBoards).toBe(true)

        logic.actions.loadMoreBoards()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.hasMoreBoards).toBe(false)
    })

    it.each([
        { query: '?order=title&search=growth', sort: 'title', search: 'growth' },
        { query: '?order=bogus', sort: '-last_viewed_at', search: '' },
    ])('reads the sort and search from the URL ($query)', async ({ query, sort, search }) => {
        await mountAt(urls.dashboardsV2() + query)

        expect(logic.values).toMatchObject({ sort, search })
        expect(requests.at(-1)?.get('order')).toEqual(sort)
    })

    it('writes the sort to the URL, leaving the default out', async () => {
        await mountAt(urls.dashboardsV2())

        logic.actions.setSort('title')
        expect(router.values.searchParams).toEqual({ order: 'title' })

        logic.actions.setSort('-last_viewed_at')
        expect(router.values.searchParams).toEqual({})
    })
})
