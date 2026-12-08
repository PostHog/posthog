import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { OrganizationMembershipLevel } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { userLogic } from 'scenes/userLogic'

import preflightJson from '~/mocks/fixtures/_preflight.json'
import { useMocks } from '~/mocks/jest'
import { membersLogic } from '~/models/membersLogic'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AvailableFeature } from '~/types'

import { InviteAccessInput, getInviteAccessSummary } from './inviteAccessSummary'
import { inviteLogic } from './inviteLogic'

const PROJECTS = [
    { id: 1, name: 'Web app' },
    { id: 2, name: 'Mobile' },
    { id: 3, name: 'Staging' },
]

function input(overrides: Partial<InviteAccessInput> = {}): InviteAccessInput {
    return {
        invite: { level: OrganizationMembershipLevel.Member, private_project_access: [] },
        accessControlAvailable: true,
        projects: PROJECTS,
        currentProjectId: 1,
        projectDefaults: { 1: 'admin', 2: 'member', 3: 'none' },
        dashboardAccess: { objectDefault: null, inherited: AccessControlLevel.Editor },
        ...overrides,
    }
}

describe('inviteLogic', () => {
    let logic: ReturnType<typeof inviteLogic.build>

    beforeEach(async () => {
        initKeaTests(true, undefined, undefined, MOCK_DEFAULT_ORGANIZATION)
        logic = inviteLogic()
        logic.mount()
        logic.actions.ensureAllMembersLoaded()
        await expectLogic(membersLogic).toDispatchActions(['loadAllMembersSuccess'])
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        ['the current user', 'john.doe@posthog.com', true],
        ['another member, in any letter case', ' Rose.Dawson@PostHog.com', true],
        ['a new person', 'new.person@example.com', false],
    ])('marks an invite row for %s', async (_description, email, isExistingMember) => {
        logic.actions.updateInviteAtIndex({ target_email: email, isValid: true }, 0)

        await expectLogic(logic).toMatchValues({
            existingMemberInviteRows: [isExistingMember],
            canSubmit: !isExistingMember,
        })
    })

    it('keeps the rows and shows no success toast when a blocked invite is submitted', async () => {
        const successToast = jest.spyOn(lemonToast, 'success')
        logic.actions.updateInviteAtIndex({ target_email: 'rose.dawson@posthog.com', isValid: true }, 0)

        await expectLogic(logic, () => {
            logic.actions.inviteTeamMembers()
        })
            .toFinishAllListeners()
            .toMatchValues({
                invitesToSend: [expect.objectContaining({ target_email: 'rose.dawson@posthog.com' })],
            })
        expect(successToast).not.toHaveBeenCalled()
    })

    describe('from the dashboard sharing modal', () => {
        let sentRequests: URLSearchParams[]

        beforeEach(async () => {
            sentRequests = []
            useMocks({
                get: {
                    '/api/users/@me/': {
                        ...MOCK_DEFAULT_USER,
                        organization: {
                            ...MOCK_DEFAULT_USER.organization,
                            available_product_features: [
                                { key: AvailableFeature.ACCESS_CONTROL, name: 'Access control' },
                            ],
                        },
                    },
                    '/_preflight/': { ...preflightJson, email_service_available: true },
                    '/api/projects/:project_id/access_controls': {
                        access_controls: [
                            { resource: 'project', organization_member: null, role: null, access_level: 'none' },
                        ],
                        default_access_level: 'admin',
                    },
                    '/api/projects/:project_id/dashboards/:dashboard_id/access_controls': {
                        access_controls: [],
                        inherited_access: { access_level: 'viewer' },
                    },
                },
                post: {
                    '/api/organizations/:organization_id/invites/bulk/': ({ request }) => {
                        sentRequests.push(new URL(request.url).searchParams)
                        return [201, [{ id: 'invite-id', target_email: 'new.person@example.com' }]]
                    },
                },
            })
            await expectLogic(userLogic, () => userLogic.actions.loadUser()).toDispatchActions(['loadUserSuccess'])
            await expectLogic(preflightLogic, () => preflightLogic.actions.loadPreflight()).toDispatchActions([
                'loadPreflightSuccess',
            ])
        })

        it('summarizes the access an invitee gets by default', async () => {
            await expectLogic(logic, () => {
                logic.actions.showInviteModal('dashboard_sharing', 1)
            })
                .toDispatchActions(['loadAllProjectAccessControlsSuccess', 'loadDashboardAccessControlsSuccess'])
                .toMatchValues({
                    inviteAccessConfigured: false,
                    inviteAccessSummaries: [
                        expect.objectContaining({
                            project: expect.objectContaining({ access: 'none' }),
                            dashboard: 'no_access',
                        }),
                    ],
                })
        })

        it('checks the current project first in an organization with many projects', async () => {
            const otherProjects = Array.from({ length: 30 }, (_, index) => ({
                ...MOCK_DEFAULT_TEAM,
                id: 2000 + index,
                name: `Project ${index}`,
            }))
            organizationLogic.actions.loadCurrentOrganizationSuccess({
                ...MOCK_DEFAULT_ORGANIZATION,
                teams: [...otherProjects, { ...MOCK_DEFAULT_TEAM, name: 'Zebra' }],
            })

            await expectLogic(logic, () => {
                logic.actions.showInviteModal('dashboard_sharing', 1)
            })
                .toDispatchActions(['loadAllProjectAccessControlsSuccess'])
                .toMatchValues({
                    inviteAccessSummaries: [
                        expect.objectContaining({
                            project: expect.objectContaining({ name: 'Zebra', access: 'none' }),
                        }),
                    ],
                })
        })

        it.each([
            ['configured when the inviter adds project access', [2], 'true'],
            ['not configured when the inviter keeps the defaults', [], 'false'],
            ['not configured when the inviter removes the access they added', [2, -2], 'false'],
        ] as const)('sends the access as %s', async (_description, projectChanges, expectedAccessConfigured) => {
            logic.actions.showInviteModal('dashboard_sharing', 1)
            logic.actions.updateInviteAtIndex({ target_email: 'new.person@example.com', isValid: true }, 0)
            for (const projectId of projectChanges) {
                if (projectId > 0) {
                    logic.actions.addProjectAccess(0, projectId, AccessControlLevel.Member)
                } else {
                    logic.actions.removeProjectAccess(0, -projectId)
                }
            }

            await expectLogic(logic, () => {
                logic.actions.inviteTeamMembers()
            }).toDispatchActions(['inviteTeamMembersSuccess'])

            expect(sentRequests.map((params) => Object.fromEntries(params))).toEqual([
                { source: 'dashboard_sharing', access_configured: expectedAccessConfigured },
            ])
        })
    })

    it('sends no source or access step when the modal opens without a source', async () => {
        const sentRequests: URLSearchParams[] = []
        useMocks({
            post: {
                '/api/organizations/:organization_id/invites/bulk/': ({ request }) => {
                    sentRequests.push(new URL(request.url).searchParams)
                    return [201, [{ id: 'invite-id', target_email: 'new.person@example.com' }]]
                },
            },
        })
        logic.actions.showInviteModal()
        logic.actions.updateInviteAtIndex({ target_email: 'new.person@example.com', isValid: true }, 0)

        await expectLogic(logic, () => {
            logic.actions.inviteTeamMembers()
        }).toDispatchActions(['inviteTeamMembersSuccess'])
        expect(sentRequests.map((params) => params.toString())).toEqual([''])
    })

    it('shows a message validation error under the field until the message changes', async () => {
        logic.actions.inviteTeamMembersFailure('', {
            status: 400,
            attr: 'message',
            code: 'invalid_url',
            detail: 'URLs are not allowed in this field.',
        })
        await expectLogic(logic).toMatchValues({ messageError: 'URLs are not allowed in this field.' })

        logic.actions.updateInviteAtIndex({ first_name: 'Jo' }, 0)
        await expectLogic(logic).toMatchValues({ messageError: 'URLs are not allowed in this field.' })

        logic.actions.updateMessage('no link this time')
        await expectLogic(logic).toMatchValues({ messageError: null })
    })

    describe('getInviteAccessSummary', () => {
        it.each([
            ['an open project and an open dashboard', input(), 'admin', 'can_view'],
            [
                'a dashboard whose own default is no access',
                input({
                    dashboardAccess: { objectDefault: AccessControlLevel.None, inherited: AccessControlLevel.Editor },
                }),
                'admin',
                'no_access',
            ],
            [
                'project-wide dashboard rule of no access with no dashboard default',
                input({ dashboardAccess: { objectDefault: null, inherited: AccessControlLevel.None } }),
                'admin',
                'no_access',
            ],
            [
                'a dashboard default that cannot reopen a project-wide no access',
                input({
                    dashboardAccess: { objectDefault: AccessControlLevel.Viewer, inherited: AccessControlLevel.None },
                }),
                'admin',
                'no_access',
            ],
            [
                'a viewer default on the dashboard',
                input({
                    dashboardAccess: { objectDefault: AccessControlLevel.Viewer, inherited: AccessControlLevel.Editor },
                }),
                'admin',
                'can_view',
            ],
            [
                'a private project, which hides the dashboard too',
                input({ projectDefaults: { 1: 'none', 2: 'member', 3: 'none' } }),
                'none',
                'no_access',
            ],
            [
                'a private project the invite grants access to',
                input({
                    invite: {
                        level: OrganizationMembershipLevel.Member,
                        private_project_access: [{ id: 1, level: AccessControlLevel.Member }],
                    },
                    projectDefaults: { 1: 'none', 2: 'member', 3: 'none' },
                }),
                'member',
                'can_view',
            ],
            [
                'an organization admin, who bypasses project and dashboard rules',
                input({
                    invite: { level: OrganizationMembershipLevel.Admin, private_project_access: [] },
                    projectDefaults: { 1: 'none', 2: 'none', 3: 'none' },
                    dashboardAccess: { objectDefault: AccessControlLevel.None, inherited: AccessControlLevel.None },
                }),
                'admin',
                'can_view',
            ],
            [
                'an organization without access control, where every member sees everything',
                input({ accessControlAvailable: false, projectDefaults: {}, dashboardAccess: 'unknown' }),
                'member',
                'can_view',
            ],
            ['dashboard rules that have not loaded', input({ dashboardAccess: 'unknown' }), 'admin', 'unknown'],
            ['project rules that have not loaded', input({ projectDefaults: {} }), 'unknown', 'unknown'],
            ['an invite that is not about a dashboard', input({ dashboardAccess: null }), 'admin', null],
        ])('resolves %s', (_description, summaryInput, expectedProjectAccess, expectedDashboard) => {
            const summary = getInviteAccessSummary(summaryInput)
            expect(summary.project?.access).toEqual(expectedProjectAccess)
            expect(summary.dashboard).toEqual(expectedDashboard)
        })

        it.each([
            ['counts other projects the invitee can open', input(), { reachable: 1, total: 2 }],
            [
                'counts a private project the invite grants',
                input({
                    invite: {
                        level: OrganizationMembershipLevel.Member,
                        private_project_access: [{ id: 3, level: AccessControlLevel.Admin }],
                    },
                }),
                { reachable: 2, total: 2 },
            ],
            [
                'waits until every other project has loaded',
                input({ projectDefaults: { 1: 'admin', 2: 'member' } }),
                null,
            ],
        ])('%s', (_description, summaryInput, expectedOtherProjects) => {
            expect(getInviteAccessSummary(summaryInput).otherProjects).toEqual(expectedOtherProjects)
        })
    })
})
