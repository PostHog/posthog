import {
    MOCK_DEFAULT_ORGANIZATION,
    MOCK_DEFAULT_ORGANIZATION_MEMBER,
    MOCK_DEFAULT_USER,
    MOCK_SECOND_ORGANIZATION_MEMBER,
    MOCK_USER_UUID,
} from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'

import { ApiConfig } from 'lib/api'
import { organizationLogic } from 'scenes/organizationLogic'
import { userLogic } from 'scenes/userLogic'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { membersLogic } from './membersLogic'

describe('membersLogic', () => {
    let logic: ReturnType<typeof membersLogic.build>

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/organizations/:organization/members/': {
                    count: 2,
                    next: null,
                    previous: null,
                    results: [MOCK_SECOND_ORGANIZATION_MEMBER, MOCK_DEFAULT_ORGANIZATION_MEMBER],
                },
            },
        })
        initKeaTests()
        userLogic().mount()
        await expectLogic(userLogic).toMatchValues({ user: expect.objectContaining({ uuid: MOCK_USER_UUID }) })
        logic = membersLogic()
        logic.mount()
    })

    describe('me and otherMembers', () => {
        it('exposes the current user as `me` before the members list loads', async () => {
            await expectLogic(logic).toMatchValues({ members: null })

            expect(logic.values.me?.user.uuid).toEqual(MOCK_USER_UUID)
            expect(logic.values.otherMembers).toEqual([])
            expect(logic.values.meFirstMembers).toEqual([])
        })

        it('keeps `me` and lists everyone else in `otherMembers` once loaded', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadAllMembers()
            }).toFinishAllListeners()

            expect(logic.values.me?.user.uuid).toEqual(MOCK_USER_UUID)
            expect(logic.values.otherMembers.map((member) => member.user.uuid)).toEqual([
                MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid,
            ])
            expect(logic.values.meFirstMembers.map((member) => member.user.uuid)).toEqual([
                MOCK_USER_UUID,
                MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid,
            ])
        })
    })

    describe('selectableMembers', () => {
        it('offers just the current user before the list loads', async () => {
            await expectLogic(logic).toMatchValues({ members: null })

            expect(logic.values.selectableMembers().map((member) => member.user.uuid)).toEqual([MOCK_USER_UUID])
        })

        it('puts the current user first and excludes the given members once loaded', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadAllMembers()
            }).toFinishAllListeners()

            expect(logic.values.selectableMembers().map((member) => member.user.uuid)).toEqual([
                MOCK_USER_UUID,
                MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid,
            ])
            expect(
                logic.values
                    .selectableMembers([MOCK_SECOND_ORGANIZATION_MEMBER.user.id], 'id')
                    .map((member) => member.user.uuid)
            ).toEqual([MOCK_USER_UUID])
        })

        it('drops the current user and returns the searched members while searching', async () => {
            await expectLogic(logic, () => {
                logic.actions.loadAllMembers()
            }).toFinishAllListeners()

            await expectLogic(logic, () => {
                logic.actions.setSearch('Rose')
            }).toDispatchActions(['loadSearchedMembersSuccess'])

            const result = logic.values.selectableMembers().map((member) => member.user.uuid)
            expect(result).not.toContain(MOCK_USER_UUID)
            expect(result).toContain(MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid)
        })
    })

    it('loads the members when the organization ID arrives after the load was asked for', async () => {
        ApiConfig.setCurrentOrganizationId(null)

        await expectLogic(logic, () => {
            logic.actions.loadAllMembers()
        }).toFinishAllListeners()
        expect(logic.values.members).toBeNull()

        await expectLogic(logic, () => {
            organizationLogic.actions.loadCurrentOrganizationSuccess(MOCK_DEFAULT_ORGANIZATION)
        }).toFinishAllListeners()
        expect(logic.values.members?.map((member) => member.user.uuid)).toEqual([
            MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid,
            MOCK_USER_UUID,
        ])
    })

    it('discards member pages when the organization changes during a request', async () => {
        const originalOrganizationId = ApiConfig.getCurrentOrganizationId()
        const requestedOrganizations: string[] = []
        useMocks({
            get: {
                '/api/organizations/:organization/members/': ({ params }) => {
                    requestedOrganizations.push(String(params.organization))
                    ApiConfig.setCurrentOrganizationId('other-organization')
                    return HttpResponse.json({
                        next: '/api/organizations/other-organization/members/?offset=1',
                        results: [MOCK_DEFAULT_ORGANIZATION_MEMBER],
                    })
                },
            },
        })

        try {
            await expectLogic(logic, () => logic.actions.loadAllMembers()).toFinishAllListeners()
            expect(logic.values.members).toBeNull()
            expect(requestedOrganizations).toEqual([originalOrganizationId])
        } finally {
            ApiConfig.setCurrentOrganizationId(originalOrganizationId)
        }
    })

    it('includes service accounts by default and isolates human-only lists and searches', async () => {
        const serviceAccount = {
            ...MOCK_SECOND_ORGANIZATION_MEMBER,
            user: {
                ...MOCK_SECOND_ORGANIZATION_MEMBER.user,
                first_name: 'Automation',
                type: 'service_account' as const,
            },
        }
        userLogic.actions.loadUserSuccess({
            ...MOCK_DEFAULT_USER,
            organization: { ...MOCK_DEFAULT_ORGANIZATION, member_count: 1 },
        })
        let serviceAccountName = 'Automation'
        useMocks({
            get: {
                '/api/organizations/:organization/members/': ({ request }) => {
                    const params = new URL(request.url).searchParams
                    const members =
                        params.get('exclude_service_accounts') !== 'true'
                            ? [
                                  MOCK_DEFAULT_ORGANIZATION_MEMBER,
                                  {
                                      ...serviceAccount,
                                      user: { ...serviceAccount.user, first_name: serviceAccountName },
                                  },
                              ]
                            : [MOCK_DEFAULT_ORGANIZATION_MEMBER]
                    const filtered = members.filter(
                        (member) => !params.get('search') || member.user.first_name.includes(params.get('search')!)
                    )
                    const offset = Number(params.get('offset') ?? 0)
                    return {
                        results: filtered.slice(offset, offset + 1),
                        next:
                            offset + 1 < filtered.length
                                ? `/api/organizations/@current/members/?offset=${offset + 1}`
                                : null,
                    }
                },
            },
        })
        const humans = membersLogic({ excludeServiceAccounts: true })
        humans.mount()

        await expectLogic(humans, () => humans.actions.loadAllMembers()).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.loadAllMembers()).toFinishAllListeners()
        expect(humans.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])
        expect(logic.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER, serviceAccount])
        expect(logic.values.memberCount).toBe(1)
        await expectLogic(humans, () => humans.actions.setSearch('Automation')).toDispatchActions([
            'loadSearchedMembersSuccess',
        ])
        expect(humans.values.filteredMembers).toEqual([])
        humans.actions.setSearch('')

        await expectLogic(logic, () => logic.actions.setSearch('Automation')).toDispatchActions([
            'loadSearchedMembersSuccess',
        ])
        expect(logic.values.filteredMembers).toEqual([serviceAccount])
        expect(humans.values.search).toBe('')
        expect(humans.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])

        serviceAccountName = 'Renamed automation'
        await expectLogic(logic, () => logic.actions.ensureAllMembersLoaded()).toFinishAllListeners()
        expect(logic.values.members?.find((member) => member.id === serviceAccount.id)?.user.first_name).toBe(
            serviceAccountName
        )
        expect(humans.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])
    })

    describe('postRemoveMember', () => {
        beforeEach(() => {
            silenceKeaLoadersErrors()
        })

        afterEach(() => {
            resumeKeaLoadersErrors()
        })

        it.each([200, 503, 0])('preserves the member removal when the user refresh returns %s', async (status) => {
            organizationLogic.mount()
            await expectLogic(organizationLogic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            await expectLogic(logic, () => {
                logic.actions.loadAllMembers()
            }).toFinishAllListeners()

            const humans = membersLogic({ excludeServiceAccounts: true })
            humans.mount()
            await expectLogic(humans, () => humans.actions.loadAllMembers()).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.setSearch('Rose')).toDispatchActions([
                'loadSearchedMembersSuccess',
            ])
            await expectLogic(humans, () => humans.actions.setSearch('Rose')).toDispatchActions([
                'loadSearchedMembersSuccess',
            ])
            expect(logic.values.memberCount).toBe(2)
            const updatedOrganization = { ...MOCK_DEFAULT_ORGANIZATION, member_count: 1 }
            useMocks({
                get: {
                    '/api/organizations/@current/': updatedOrganization,
                    '/api/users/@me/': () =>
                        status === 0
                            ? HttpResponse.error()
                            : [status, { ...MOCK_DEFAULT_USER, organization: updatedOrganization }],
                },
            })

            await expectLogic(logic, () => {
                logic.actions.postRemoveMember(MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid)
            }).toFinishAllListeners()

            expect(logic.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])
            expect(humans.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])
            for (const cache of [logic, humans]) {
                expect(cache.values.filteredMembers.map((member) => member.user.uuid)).not.toContain(
                    MOCK_SECOND_ORGANIZATION_MEMBER.user.uuid
                )
            }
            expect(organizationLogic.values.currentOrganization?.member_count).toBe(1)
            expect(userLogic.values.user?.uuid).toBe(MOCK_USER_UUID)
            expect(userLogic.values.user?.organization?.member_count).toBe(status === 200 ? 1 : 2)
            expect(logic.values.memberCount).toBe(status === 200 ? 1 : 2)
        })
    })
})
