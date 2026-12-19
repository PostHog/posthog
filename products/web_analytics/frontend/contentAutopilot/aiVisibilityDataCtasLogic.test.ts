import { clearLogoutScopedStorage } from 'lib/utils/logoutScopedStorage'

import { initKeaTests } from '~/test/init'

import { aiVisibilityDataCtasLogic } from './aiVisibilityDataCtasLogic'

describe('aiVisibilityDataCtasLogic', () => {
    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
    })

    it.each([
        ['keeps a dismissal for the same person', false, ['logs']],
        ['forgets a dismissal once they sign out', true, []],
    ])('%s', (_, signsOut, expected) => {
        const logic = aiVisibilityDataCtasLogic()
        logic.mount()
        logic.actions.dismissCta('logs')
        logic.unmount()

        if (signsOut) {
            clearLogoutScopedStorage()
        }
        initKeaTests()
        const next = aiVisibilityDataCtasLogic()
        next.mount()

        expect(next.values.dismissed).toEqual(expected)
        next.unmount()
    })
})
