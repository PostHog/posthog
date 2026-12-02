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
})
