import { expectLogic } from 'kea-test-utils'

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
            logic.actions.setEditingPolicyValue('service_account_id', 'existing-account')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toBeFalsy()
            logic.actions.setNewServiceAccountName('Deploys')
            expect(logic.values.editingPolicyValidationErrors.service_account_id).toBeTruthy()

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
        name: 'Deploys',
        issuer: 'https://token.actions.githubusercontent.com',
        subject_name: 'acme/web',
        subject: '1234',
        conditions: {},
        scopes: ['annotation:write'],
        service_account_id: null,
    }

    it.each([
        ['leaves the account alone while the field is hidden', false, undefined, false],
        ['sends the chosen account, or none, for a new policy', true, undefined, true],
        ['sends the account of an edited policy when the admin changed it', true, 'other-account', true],
        ['leaves the account of an edited policy alone when unchanged', true, null, false],
    ])('%s', (_name, showServiceAccount, savedServiceAccountId, sent) => {
        expect('service_account_id' in policyPayload(form, showServiceAccount, savedServiceAccountId)).toBe(sent)
    })
})
