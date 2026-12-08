import { MOCK_DEFAULT_ORGANIZATION_MEMBER, MOCK_SECOND_ORGANIZATION_MEMBER } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { rolesLogic } from './rolesLogic'

describe('rolesLogic', () => {
    it('loads human and service account candidates only when the membership editor opens', async () => {
        const serviceAccount = {
            ...MOCK_SECOND_ORGANIZATION_MEMBER,
            user: { ...MOCK_SECOND_ORGANIZATION_MEMBER.user, type: 'service_account' as const },
        }
        const memberRequests: string[] = []
        initKeaTests()
        useMocks({
            get: {
                '/api/organizations/:organization/roles/': { results: [] },
                '/api/organizations/:organization/members/': ({ request }) => {
                    memberRequests.push(request.url)
                    return {
                        results: [MOCK_DEFAULT_ORGANIZATION_MEMBER, serviceAccount],
                        next: null,
                    }
                },
            },
        })
        const logic = rolesLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(memberRequests).toEqual([])

        await expectLogic(logic, () => logic.actions.openCreateRoleModal()).toFinishAllListeners()
        expect(logic.values.addableMembers.map((member) => member.uuid)).toEqual(
            expect.arrayContaining([MOCK_DEFAULT_ORGANIZATION_MEMBER.user.uuid, serviceAccount.user.uuid])
        )
        expect(memberRequests).toHaveLength(1)
        expect(new URL(memberRequests[0]).searchParams.get('exclude_service_accounts')).not.toBe('true')
    })
})
