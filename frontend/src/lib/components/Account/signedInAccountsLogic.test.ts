import { expectLogic } from 'kea-test-utils'

import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'

import type { SignedInAccountApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

// A real BroadcastChannel reaches every channel in the Jest worker, including pages that other test files left mounted.
jest.mock('lib/utils/accountChangeChannel', () => ({
    broadcastAccountChange: jest.fn(),
    listenForAccountChange: () => () => {},
}))

const account = (id: string, isCurrent: boolean): SignedInAccountApi => ({
    id,
    email: `${id}@example.com`,
    first_name: '',
    last_name: '',
    is_current: isCurrent,
})

describe('signedInAccountsLogic', () => {
    let addRequests: number

    beforeEach(() => {
        addRequests = 0
    })

    it.each([
        ['a current account parks it before the login form', [account('one', true), account('two', false)], 1],
        ['no current account opens the login form at once', [account('one', false), account('two', false)], 0],
    ])('adding an account with %s', async (_, accounts, expectedAddRequests) => {
        useMocks({
            get: { '/api/login/accounts/': () => [200, { accounts, max_accounts: 3 }] },
            post: {
                '/api/login/accounts/add/': () => {
                    addRequests += 1
                    return [204]
                },
            },
        })
        initKeaTests()
        const originalLocation = window.location
        Object.defineProperty(window, 'location', {
            configurable: true,
            value: { ...originalLocation, replace: jest.fn() },
        })
        const logic = signedInAccountsLogic()
        logic.mount()

        try {
            await expectLogic(logic, () => logic.actions.loadSignedInAccounts()).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.addAccount()).toFinishAllListeners()

            expect(addRequests).toEqual(expectedAddRequests)
            expect(logic.values.showAccountChooser).toEqual(expectedAddRequests === 1)
        } finally {
            Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
        }
    })
})
