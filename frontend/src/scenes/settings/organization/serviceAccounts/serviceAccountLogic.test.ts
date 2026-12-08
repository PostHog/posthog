import { expectLogic } from 'kea-test-utils'

import { dayjs } from 'lib/dayjs'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { serviceAccountLogic } from './serviceAccountLogic'

const account = { id: 'account-one', name: 'Build runner', is_active: true, created_at: '2026-01-01T00:00:00Z' }
const key: ServiceAccountAPIKeyApi = {
    description: null,
    last_rolled_at: null,
    id: 'key-one',
    label: 'Terraform',
    mask_value: 'phx_...demo',
    scopes: ['feature_flag:read'],
    scoped_teams: [1],
    scoped_organizations: ['org-one'],
    created_at: '2026-01-01T00:00:00Z',
    last_used_at: null,
    expires_at: null,
}
const props = { organizationId: 'org-one', accountId: account.id }

describe('serviceAccountLogic', () => {
    beforeEach(() => {
        initKeaTests()
        useMocks({
            get: {
                '/api/organizations/:organization_id/service_accounts/:id/': account,
                '/api/organizations/:organization_id/service_accounts/:id/api_keys/': [key],
            },
        })
    })

    it('validates input, retains failed input for retry, and shows the secret only until dismissed', async () => {
        let fail = true
        const bodies: unknown[] = []
        useMocks({
            post: {
                '/api/organizations/org-one/service_accounts/account-one/api_keys/': async ({ request }) => {
                    bodies.push(await request.json())
                    return fail
                        ? [
                              400,
                              {
                                  type: 'validation_error',
                                  code: 'invalid_input',
                                  detail: 'Choose an accessible project.',
                                  attr: 'scoped_teams',
                              },
                          ]
                        : [201, { ...key, value: 'phx_fake_service_account_key' }]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadAccountSuccess', 'loadApiKeysSuccess'])
        logic.actions.startKeyCreation()
        logic.actions.setKeyFormValue('label', '   ')
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions(['submitKeyFormFailure'])
        expect(logic.values.keyFormErrors).toMatchObject({
            label: 'Enter a label for the key.',
            scopes: ['Select at least one scope.'],
        })
        expect(bodies).toEqual([])
        expect(logic.values.keyWriteError).toBeNull()
        logic.actions.setKeyFormValue('label', ' Terraform ')
        logic.actions.setScopePreset('local_evaluation')
        logic.actions.setKeyFormValue('scoped_teams', [1])
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions(['submitKeyFormFailure'])
        expect(logic.values.keyView).toBe('form')
        expect(logic.values.isKeyFormSubmitting).toBe(false)
        expect(logic.values.keyWriteError).toBe('Choose an accessible project.')
        expect(logic.values.keyForm.label).toBe(' Terraform ')
        fail = false
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions([
            'submitKeyFormSuccess',
            'loadApiKeysSuccess',
        ])
        expect(bodies).toEqual(
            Array(2).fill({
                description: '',
                label: 'Terraform',
                scopes: ['feature_flag:read'],
                scoped_teams: [1],
                expires_at: null,
            })
        )
        expect(logic.values.keyView).toBe('secret')
        expect(logic.values.createdKeyValue).toBe('phx_fake_service_account_key')
        expect(logic.values.apiKeys).toEqual([key])
        expect(JSON.stringify(logic.values.apiKeys)).not.toContain('phx_fake')
        logic.actions.finishKeyAction()
        expect(logic.values.createdKeyValue).toBeNull()
        logic.actions.startKeyCreation()
        expect(logic.values.keyForm.label).toBe('')
        expect(logic.values.keyForm.scopes).toEqual([])
        expect(logic.values.createdKeyValue).toBeNull()
    })

    it.each(['create', 'roll'] as const)(
        'does not reveal a late %s response after closing and reopening the modal',
        async (operation) => {
            let respond!: () => void
            let started!: () => void
            const responseReady = new Promise<void>((resolve) => {
                respond = resolve
            })
            const requestStarted = new Promise<void>((resolve) => {
                started = resolve
            })
            useMocks({
                post: {
                    [`/api/organizations/org-one/service_accounts/account-one/api_keys/${operation === 'roll' ? 'key-one/roll/' : ''}`]:
                        async () => {
                            started()
                            await responseReady
                            return [201, { ...key, value: 'phx_fake_service_account_key' }]
                        },
                },
            })
            const logic = serviceAccountLogic(props)
            const unmount = logic.mount()
            logic.actions.startKeyCreation()
            logic.actions.setKeyFormValue('label', 'Terraform')
            logic.actions.setScopePreset('local_evaluation')
            if (operation === 'roll') {
                logic.actions.startKeyRoll(key)
            }
            const submitting =
                operation === 'roll'
                    ? logic.asyncActions.submitKeyAction()
                    : logic.asyncActions.submitKeyFormRequest(logic.values.keyForm)
            await requestStarted
            unmount()
            const reopened = serviceAccountLogic(props)
            reopened.mount()
            respond()
            await submitting
            expect(reopened.values.createdKeyValue).toBeNull()
        }
    )

    it('sends expiry and scopes allowed by the selected project restrictions', async () => {
        let body: Record<string, unknown> = {}
        useMocks({
            post: {
                '/api/organizations/org-one/service_accounts/account-one/api_keys/': async ({ request }) => {
                    body = (await request.json()) as Record<string, unknown>
                    return [201, { ...key, value: 'phx_fake_service_account_key' }]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        logic.actions.startKeyCreation()
        logic.actions.setKeyFormValue('label', 'Terraform')
        logic.actions.setScopeAccess(['feature_flag', 'user', 'organization'], 'write')
        expect(logic.values.keyForm.scopes).toContain('user:read')
        expect(logic.values.keyForm.scopes).not.toContain('user:write')
        logic.actions.setKeyFormValue('scoped_teams', [1])
        logic.actions.setKeyFormValue('expiration', '30')
        const earliest = dayjs().add(30, 'day')
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions(['submitKeyFormSuccess'])
        expect(body).toMatchObject({
            label: 'Terraform',
            scopes: ['feature_flag:write', 'user:read'],
            scoped_teams: [1],
        })
        expect(typeof body.expires_at).toBe('string')
        expect(dayjs(body.expires_at as string).isBefore(earliest)).toBe(false)
        expect(dayjs(body.expires_at as string).isAfter(dayjs().add(30, 'day'))).toBe(false)
    })
    it('edits the selected key, preserving expiry and failed input until a successful retry', async () => {
        let fail = true
        const bodies: unknown[] = []
        const existing = { ...key, description: 'Old description', expires_at: '2020-01-01T00:00:00Z' }
        let saved: ServiceAccountAPIKeyApi = existing
        useMocks({
            get: { '/api/organizations/org-one/service_accounts/account-one/api_keys/': () => [200, [saved]] },
            patch: {
                '/api/organizations/org-one/service_accounts/account-one/api_keys/key-one/': async ({ request }) => {
                    const body = (await request.json()) as Partial<ServiceAccountAPIKeyApi>
                    bodies.push(body)
                    if (fail) {
                        return [400, { detail: 'Choose an accessible project.' }]
                    }
                    saved = { ...existing, ...body }
                    return [200, saved]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        logic.actions.startKeyEdit(existing)
        expect(logic.values.keyForm).toMatchObject({
            label: key.label,
            description: existing.description,
            expiration: 'keep',
        })
        logic.actions.setKeyFormValues({
            label: 'Updated',
            description: '',
            scopes: ['insight:read'],
            scoped_teams: [],
        })
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions(['submitKeyFormFailure'])
        expect(logic.values.keyForm.label).toBe('Updated')
        expect(logic.values.keyWriteError).toBe('Choose an accessible project.')
        fail = false
        await expectLogic(logic, () => logic.actions.submitKeyForm()).toDispatchActions([
            'submitKeyFormSuccess',
            'loadApiKeysSuccess',
        ])
        expect(bodies).toEqual(
            Array(2).fill({ label: 'Updated', description: '', scopes: ['insight:read'], scoped_teams: [] })
        )
        expect(logic.values.keyView).toBe('list')
        expect(logic.values.createdKeyValue).toBeNull()
        expect(logic.values.apiKeys?.[0]).toMatchObject({
            label: 'Updated',
            description: '',
            expires_at: existing.expires_at,
        })
    })

    it('keeps roll confirmation after failure and reveals the replacement secret only once', async () => {
        let fail = true
        let body: Record<string, unknown> = {}
        useMocks({
            post: {
                '/api/organizations/org-one/service_accounts/account-one/api_keys/key-one/roll/': async ({
                    request,
                }) => {
                    body = (await request.json()) as Record<string, unknown>
                    return fail
                        ? [403, { detail: 'Enable this service account before rolling an API key.' }]
                        : [200, { ...key, value: 'phx_fake_replacement' }]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        logic.actions.startKeyRoll({ ...key, expires_at: '2020-01-01T00:00:00Z' })
        expect(logic.values.rollExpiration).toBe('30')
        logic.actions.setRollExpiration('7')
        await expectLogic(logic, () => logic.actions.submitKeyAction()).toDispatchActions(['submitKeyActionFailure'])
        expect(logic.values.keyView).toBe('roll')
        expect(logic.values.selectedKey?.id).toBe(key.id)
        expect(logic.values.keyWriteError).toContain('Enable this service account')
        expect(logic.values.createdKeyValue).toBeNull()
        fail = false
        const earliest = dayjs().add(7, 'day')
        await expectLogic(logic, () => logic.actions.submitKeyAction()).toDispatchActions([
            'submitKeyActionSuccess',
            'loadApiKeysSuccess',
        ])
        expect(typeof body.expires_at).toBe('string')
        expect(dayjs(body.expires_at as string).isBefore(earliest)).toBe(false)
        expect(dayjs(body.expires_at as string).isAfter(dayjs().add(7, 'day'))).toBe(false)
        expect(logic.values.createdKeyValue).toBe('phx_fake_replacement')
        expect(logic.values.keyView).toBe('secret')
        expect(logic.values.apiKeys).toEqual([key])
        logic.actions.finishKeyAction()
        expect(logic.values.createdKeyValue).toBeNull()
    })

    it.each([204, 404])('deletes only the selected key and handles response %s', async (status) => {
        const other = { ...key, id: 'key-two', label: 'Other key' }
        let keys = [key, other]
        let fail = true
        let deletes = 0
        useMocks({
            get: { '/api/organizations/org-one/service_accounts/account-one/api_keys/': () => [200, keys] },
            delete: {
                '/api/organizations/org-one/service_accounts/account-one/api_keys/key-one/': () => {
                    deletes++
                    if (fail) {
                        return [500, { detail: 'Please retry.' }]
                    }
                    keys = [other]
                    return status === 204 ? [204] : [404, { detail: 'Not found.' }]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadApiKeysSuccess'])
        logic.actions.startKeyDeletion(key)
        logic.actions.finishKeyAction()
        expect(deletes).toBe(0)
        logic.actions.startKeyDeletion(key)
        await expectLogic(logic, () => logic.actions.submitKeyAction()).toDispatchActions(['submitKeyActionFailure'])
        expect(logic.values.keyView).toBe('delete')
        expect(logic.values.apiKeys).toEqual([key, other])
        fail = false
        await expectLogic(logic, () => logic.actions.submitKeyAction()).toDispatchActions([
            'submitKeyActionSuccess',
            'loadApiKeysSuccess',
        ])
        expect(logic.values.apiKeys).toEqual([other])
        expect(logic.values.keyView).toBe('list')
        expect(logic.values.selectedKey).toBeNull()
    })

    it('keeps the saved name when a title rename is rejected and saves a trimmed retry', async () => {
        let fail = true
        const bodies: unknown[] = []
        useMocks({
            patch: {
                '/api/organizations/org-one/service_accounts/account-one/': async ({ request }) => {
                    const body = (await request.json()) as { name: string }
                    bodies.push(body)
                    return fail ? [400, { detail: 'Name is too long.' }] : [200, { ...account, ...body }]
                },
            },
        })
        const logic = serviceAccountLogic(props)
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadAccountSuccess'])
        await expectLogic(logic, () => logic.actions.renameAccount(' CI runner ')).toDispatchActions([
            'accountRenameFailed',
        ])
        expect(logic.values.account?.name).toBe('Build runner')
        fail = false
        await expectLogic(logic, () => logic.actions.renameAccount(' CI runner ')).toDispatchActions([
            'loadAccountSuccess',
        ])
        expect(bodies).toEqual([{ name: 'CI runner' }, { name: 'CI runner' }])
        expect(logic.values.account?.name).toBe('CI runner')
    })
})
