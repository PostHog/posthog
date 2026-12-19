import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'

import { initKeaTests } from '~/test/init'

import { todayHomeLogic } from './todayHomeLogic'

describe('todayHomeLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it('keeps the previous recents page when the request fails after the logic unmounts', async () => {
        let rejectRequest: (error: Error) => void = () => {}
        jest.spyOn(api.fileSystem, 'list').mockReturnValue(
            new Promise((_, reject) => {
                rejectRequest = reject
            })
        )
        const logic = todayHomeLogic()

        await expectLogic(logic, () => {
            logic.mount()
            logic.unmount()
            rejectRequest(new Error('Network request failed'))
        })
            .toDispatchActions([logic.actionCreators.loadRecentsSuccess({ entries: [], hasNext: false })])
            .toNotHaveDispatchedActions(['loadRecentsFailure'])
    })

    it('keeps newer recents when an older overlapping request fails', async () => {
        const page = (id: string): Awaited<ReturnType<typeof api.fileSystem.list>> => ({
            results: [{ id, path: `Unfiled/Insights/${id}`, type: 'insight' }],
            count: 1,
            users: [],
        })
        let rejectOlderRequest: (error: Error) => void = () => {}
        const list = jest.spyOn(api.fileSystem, 'list').mockResolvedValue(page('older'))
        const logic = todayHomeLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        list.mockResolvedValue(page('newer')).mockReturnValueOnce(
            new Promise((_, reject) => {
                rejectOlderRequest = reject
            })
        )
        const olderLoad = logic.asyncActions.loadRecents()
        await logic.asyncActions.loadRecents()
        rejectOlderRequest(new Error('Network request failed'))
        await olderLoad

        expect(logic.values.recentsPage.entries).toEqual(page('newer').results)
        logic.unmount()
    })
})
