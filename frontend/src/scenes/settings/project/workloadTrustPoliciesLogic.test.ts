import { expectLogic } from 'kea-test-utils'

import type { WorkloadProviderApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    policyPayload,
    workloadTrustPoliciesLogic,
    type WorkloadTrustPolicyFormValues,
} from './workloadTrustPoliciesLogic'

describe('workloadTrustPoliciesLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('forgets a subject lookup when another policy opens', async () => {
        const logic = workloadTrustPoliciesLogic()
        logic.mount()
        logic.actions.lookUpSubjectSuccess({ subject: '1234', subject_name: 'acme/web', found_via: 'GitHub' })

        await expectLogic(logic, () => {
            logic.actions.setEditingPolicyId('new')
        }).toMatchValues({ subjectLookup: null })
    })

    describe('creating a service account from the policy form', () => {
        beforeEach(() => {
            useMocks({
                post: {
                    '/api/organizations/:organization_id/service_accounts/': {
                        id: 'new-account',
                        name: 'Deploys',
                        is_active: true,
                    },
                },
            })
        })

        it('blocks saving until the account exists, then selects it', async () => {
            const logic = workloadTrustPoliciesLogic()
            logic.mount()
            logic.actions.setEditingPolicyId('new')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toEqual('Choose a service account')
            logic.actions.setEditingPolicyValue('service_account_id', 'existing-account')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toBeFalsy()
            logic.actions.setNewServiceAccountName('Deploys')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toEqual(
                'Create the service account or cancel'
            )

            await expectLogic(logic, () => {
                logic.actions.createServiceAccount()
            })
                .toDispatchActions(['createServiceAccountSuccess', 'setNewServiceAccountName'])
                .toMatchValues({ newServiceAccountName: null })

            expect(logic.values.editingPolicy.service_account_id).toEqual('new-account')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toBeFalsy()
            expect(logic.values.serviceAccounts?.map((account) => account.id)).toContain('new-account')
        })

        it('leaves the selection alone when the admin cancels during creation', async () => {
            const logic = workloadTrustPoliciesLogic()
            logic.mount()
            logic.actions.setEditingPolicyId('new')
            logic.actions.setEditingPolicyValue('service_account_id', 'existing-account')
            logic.actions.setNewServiceAccountName('Deploys')

            await expectLogic(logic, () => {
                logic.actions.createServiceAccount()
                logic.actions.setNewServiceAccountName(null)
            }).toDispatchActions(['createServiceAccountSuccess'])

            expect(logic.values.editingPolicy.service_account_id).toEqual('existing-account')
            expect(logic.values.serviceAccounts?.map((account) => account.id)).toContain('new-account')
        })

        it('leaves a form opened during creation alone', async () => {
            const logic = workloadTrustPoliciesLogic()
            logic.mount()
            logic.actions.setEditingPolicyId('new')
            logic.actions.setNewServiceAccountName('Deploys')

            await expectLogic(logic, () => {
                logic.actions.createServiceAccount()
                logic.actions.setEditingPolicyId(null)
                logic.actions.setEditingPolicyId('new')
            }).toDispatchActions(['createServiceAccountSuccess'])

            expect(logic.values.editingPolicy.service_account_id).toBeNull()
        })
    })

    it('lists active service accounts from every page', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/service_accounts/': ({ request }) => {
                    const offset = Number(new URL(request.url).searchParams.get('offset') ?? 0)
                    const account = (id: string, is_active: boolean): Record<string, unknown> => ({
                        id,
                        name: id,
                        is_active,
                    })
                    return offset === 0
                        ? [200, { results: [account('first', true), account('off', false)], next: 'next-page' }]
                        : [200, { results: [account('second', true)], next: null }]
                },
            },
        })
        const logic = workloadTrustPoliciesLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.loadServiceAccounts()
        }).toDispatchActions(['loadServiceAccountsSuccess'])

        expect(logic.values.serviceAccounts?.map((account) => account.id)).toEqual(['first', 'second'])
    })

    const form: WorkloadTrustPolicyFormValues = {
        name: 'Agents',
        issuer: 'https://issuer.example.com',
        subject_name: '',
        subject: 'iss_abc123',
        conditions: {},
        scopes: ['annotation:write'],
        service_account_id: 'account-1',
    }

    it.each([
        ['a CI provider', false, true],
        ['an agent provider', true, false],
    ])('sends a name only for %s', (_name, subjectNameIsSubject, sendsName) => {
        const payload = policyPayload(form, { subject_name_is_subject: subjectNameIsSubject } as WorkloadProviderApi)

        expect('subject_name' in payload).toBe(sendsName)
    })
})
