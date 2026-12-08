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

const account = (id: string, isCurrent: boolean, requiresSignIn = false): SignedInAccountApi => ({
    id,
    email: `${id}@example.com`,
    first_name: '',
    last_name: '',
    is_current: isCurrent,
    requires_sign_in: requiresSignIn,
})

describe('signedInAccountsLogic', () => {
    let addRequests: number
    let switchRequests: number
    let removedAccountIds: string[]

    beforeEach(() => {
        addRequests = 0
        switchRequests = 0
        removedAccountIds = []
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

    it('choosing an account after a logout opens the login form instead of switching', async () => {
        useMocks({
            get: { '/api/login/accounts/': () => [200, { accounts: [account('one', false, true)], max_accounts: 3 }] },
            post: {
                '/api/login/accounts/switch/': () => {
                    switchRequests += 1
                    return [204]
                },
            },
        })
        initKeaTests()
        const logic = signedInAccountsLogic()
        logic.mount()
        await expectLogic(logic, () => logic.actions.loadSignedInAccounts()).toFinishAllListeners()

        await expectLogic(logic, () => logic.actions.switchAccount(logic.values.accounts[0])).toFinishAllListeners()

        expect(switchRequests).toEqual(0)
        expect(logic.values.showAccountChooser).toEqual(false)
    })

    it('removing a parked account logs it out and leaves the rest listed', async () => {
        let accounts = [account('one', true), account('two', false)]
        useMocks({
            get: { '/api/login/accounts/': () => [200, { accounts, max_accounts: 3 }] },
            post: {
                '/api/login/accounts/remove/': async ({ request }) => {
                    const { account_id } = (await request.json()) as { account_id: string }
                    removedAccountIds.push(account_id)
                    accounts = accounts.filter((listed) => listed.id !== account_id)
                    return [204]
                },
            },
        })
        initKeaTests()
        const logic = signedInAccountsLogic()
        logic.mount()
        await expectLogic(logic, () => logic.actions.loadSignedInAccounts()).toFinishAllListeners()

        await expectLogic(logic, () => logic.actions.removeAccount(logic.values.accounts[1])).toFinishAllListeners()

        expect(removedAccountIds).toEqual(['two'])
        expect(logic.values.accounts.map((listed) => listed.id)).toEqual(['one'])
        expect(logic.values.removingAccountId).toBeNull()
    })
})
