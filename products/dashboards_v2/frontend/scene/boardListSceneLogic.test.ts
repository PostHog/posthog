import { expectLogic } from 'kea-test-utils'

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
    created_by: null,
    last_viewed_at: null,
})

describe('boardListSceneLogic', () => {
    let deleted: string[]
    let logic: ReturnType<typeof boardListSceneLogic.build>

    beforeEach(async () => {
        deleted = []
        initKeaTests()
        useMocks({
            get: { '/api/projects/:team_id/dashboard_v2/boards/': { results: [summary('2'), summary('1')] } },
            delete: {
                '/api/projects/:team_id/dashboard_v2/boards/:uid/': ({ params }) => {
                    deleted.push(params.uid as string)
                    return [204]
                },
            },
        })
        logic = boardListSceneLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        jest.useRealTimers()
        logic.unmount()
    })

    it.each([
        { undo: false, expectedDeleted: ['1'], expectedUids: ['2'] },
        { undo: true, expectedDeleted: [], expectedUids: ['2', '1'] },
    ])('deletes only once the undo window passes (undo: $undo)', async ({ undo, expectedDeleted, expectedUids }) => {
        // Fake only the undo window: the mocked API needs real timers to answer.
        jest.useFakeTimers()
        logic.actions.deleteBoard(summary('1'))
        expect(logic.values.boards.map((board) => board.uid)).toEqual(['2'])
        if (undo) {
            logic.actions.undoDeleteBoard(summary('1'))
        }

        jest.advanceTimersByTime(10_000)
        jest.useRealTimers()
        await expectLogic(logic).toFinishAllListeners()

        expect(deleted).toEqual(expectedDeleted)
        expect(logic.values.boards.map((board) => board.uid)).toEqual(expectedUids)
    })
})
