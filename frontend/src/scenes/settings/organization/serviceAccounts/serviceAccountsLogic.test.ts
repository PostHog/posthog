import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { urls } from 'scenes/urls'

import type { ServiceAccountApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { serviceAccountsLogic } from './serviceAccountsLogic'

const account: ServiceAccountApi = {
    id: '11111111-1111-4111-8111-111111111111',
    name: 'Build runner',
    user: {
        id: 2,
        uuid: '22222222-2222-4222-8222-222222222222',
        type: 'service_account',
        first_name: 'Build runner',
        email: 'user-22222222-2222-4222-8222-222222222222@service.example.com',
        hedgehog_config: null,
    },
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
}

describe('serviceAccountsLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('includes accounts on later pages in search results', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/service_accounts/': ({ request }) =>
                    new URL(request.url).searchParams.get('offset') === '0'
                        ? { results: [account], next: 'http://localhost/next' }
                        : { results: [{ ...account, id: 'second', name: 'Export runner' }], next: null },
            },
        })
        const logic = serviceAccountsLogic({ organizationId: 'org-one' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadAccountsSuccess'])
        logic.actions.setSearch(' export ')
        expect(logic.values.filteredAccounts.map((item) => item.id)).toEqual(['second'])
    })

    it('keeps a failed form open and opens the created account after retry', async () => {
        let fail = true
        const bodies: unknown[] = []
        useMocks({
            get: { '/api/organizations/:organization_id/service_accounts/': { results: [], next: null } },
            post: {
                '/api/organizations/:organization_id/service_accounts/': async ({ request }) => {
                    bodies.push(await request.json())
                    return fail ? [500, { detail: 'Unavailable' }] : [201, account]
                },
            },
        })
        const logic = serviceAccountsLogic({ organizationId: 'org-one' })
        logic.mount()
        logic.actions.setCreating(true)
        const capture = jest.spyOn(posthog, 'capture')
        capture.mockClear()
        logic.actions.setNewAccountValue('name', '   ')
        await expectLogic(logic, () => logic.actions.submitNewAccount()).toDispatchActions(['submitNewAccountFailure'])
        expect(logic.values.newAccountErrors.name).toBe('Enter a name for the service account.')
        expect(logic.values.createFailed).toBe(false)
        expect(bodies).toEqual([])
        expect(capture).not.toHaveBeenCalledWith('service account creation failed')
        logic.actions.setNewAccountValue('name', ' Build runner ')
        await expectLogic(logic, () => logic.actions.submitNewAccount()).toDispatchActions(['submitNewAccountFailure'])
        expect(logic.values.creating).toBe(true)
        expect(logic.values.createFailed).toBe(true)
        expect(capture).toHaveBeenCalledWith('service account creation failed')
        expect(logic.values.newAccount.name).toBe(' Build runner ')
        fail = false
        await expectLogic(logic, () => logic.actions.submitNewAccount()).toDispatchActions(['submitNewAccountSuccess'])
        expect(bodies).toEqual([{ name: 'Build runner' }, { name: 'Build runner' }])
        expect(logic.values.creating).toBe(false)
        expect(router.values.location.pathname).toEqual(expect.stringContaining(urls.serviceAccount(account.id)))
    })

    it('keeps the rename dialog open on failure and closes it after a successful retry', async () => {
        let fail = true
        const bodies: unknown[] = []
        useMocks({
            get: { '/api/organizations/:organization_id/service_accounts/': { results: [account], next: null } },
            patch: {
                [`/api/organizations/org-one/service_accounts/${account.id}/`]: async ({ request }) => {
                    bodies.push(await request.json())
                    return fail ? [400, { detail: 'Name is too long.' }] : [200, { ...account, name: 'CI runner' }]
                },
            },
        })
        const logic = serviceAccountsLogic({ organizationId: 'org-one' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadAccountsSuccess'])
        logic.actions.startRename(account)
        expect(logic.values.accountRename.name).toBe('Build runner')
        logic.actions.setAccountRenameValue('name', ' CI runner ')
        await expectLogic(logic, () => logic.actions.submitAccountRename()).toDispatchActions([
            'submitAccountRenameFailure',
        ])
        expect(logic.values.renamingAccount).toEqual(account)
        expect(logic.values.renameError).toBe('Name is too long.')
        fail = false
        await expectLogic(logic, () => logic.actions.submitAccountRename()).toDispatchActions([
            'submitAccountRenameSuccess',
            'loadAccounts',
        ])
        expect(bodies).toEqual([{ name: 'CI runner' }, { name: 'CI runner' }])
        expect(logic.values.renamingAccount).toBeNull()
        expect(logic.values.renameError).toBeNull()
    })
})
