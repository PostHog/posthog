import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { exclusiveMembershipLogic } from './exclusiveMembershipLogic'

const SERVER_PAGE_SIZE = 2
const MEMBERS = ['ada', 'alan', 'grace'].map((name, index) => ({
    id: index + 1,
    uuid: `0198aaaa-0000-4000-8000-00000000000${index + 1}`,
    distinct_id: name,
    first_name: name,
    last_name: '',
    email: `${name}@example.com`,
    is_email_verified: true,
    hedgehog_config: null,
    role_at_organization: null,
}))

describe('exclusiveMembershipLogic', () => {
    let logic: ReturnType<typeof exclusiveMembershipLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/members/in_other_organizations/': (req) => {
                    const offset = Number(new URL(req.request.url).searchParams.get('offset') ?? 0)
                    return [
                        200,
                        {
                            count: MEMBERS.length,
                            next: null,
                            previous: null,
                            results: MEMBERS.slice(offset, offset + SERVER_PAGE_SIZE),
                        },
                    ]
                },
            },
        })
        initKeaTests()
        logic = exclusiveMembershipLogic()
        logic.mount()
    })

    it('appends the next page after the members already loaded', async () => {
        await expectLogic(logic)
            .toDispatchActions(['loadMembersInOtherOrganizationsSuccess'])
            .toMatchValues({
                membersInOtherOrganizations: MEMBERS.slice(0, SERVER_PAGE_SIZE),
                hasMoreMembersInOtherOrganizations: true,
            })

        await expectLogic(logic, () => {
            logic.actions.loadMoreMembersInOtherOrganizations()
        })
            .toDispatchActions(['loadMoreMembersInOtherOrganizationsSuccess'])
            .toMatchValues({
                membersInOtherOrganizations: MEMBERS,
                membersInOtherOrganizationsCount: MEMBERS.length,
                hasMoreMembersInOtherOrganizations: false,
            })
    })
})
