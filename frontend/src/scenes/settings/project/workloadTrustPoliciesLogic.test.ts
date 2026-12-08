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

    it('selects a service account created from the policy form', async () => {
        useMocks({
            post: {
                '/api/organizations/:organization_id/service_accounts/': {
                    id: 'new-account',
                    name: 'Deploys',
                    is_active: true,
                },
            },
        })
        const logic = workloadTrustPoliciesLogic()
        logic.mount()
        logic.actions.setEditingPolicyId('new')
        logic.actions.setNewServiceAccountName('Deploys')

        await expectLogic(logic, () => {
            logic.actions.createServiceAccount()
        })
            .toDispatchActions(['createServiceAccountSuccess', 'setNewServiceAccountName'])
            .toMatchValues({ newServiceAccountName: null })

        expect(logic.values.editingPolicy.service_account_id).toEqual('new-account')
        expect(logic.values.serviceAccounts?.map((account) => account.id)).toContain('new-account')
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
        ['leaves the account alone while the field is hidden', false, false],
        ['sends the chosen account, or none, while the field is shown', true, true],
    ])('%s', (_name, showServiceAccount, sent) => {
        expect('service_account_id' in policyPayload(form, showServiceAccount)).toBe(sent)
    })
})
