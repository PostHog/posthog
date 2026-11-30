import { expectLogic } from 'kea-test-utils'

import { dayjs } from 'lib/dayjs'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { serviceAccountLogic } from './serviceAccountLogic'

const account = { id: 'account-one', name: 'Build runner', is_active: true, created_at: '2026-01-01T00:00:00Z' }
const key: ServiceAccountAPIKeyApi = {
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
            Array(2).fill({ label: 'Terraform', scopes: ['feature_flag:read'], scoped_teams: [1], expires_at: null })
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
})
