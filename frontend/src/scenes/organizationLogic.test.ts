import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { OrganizationMembershipLevel } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { globalModalsLogic } from '~/layout/globalModalsLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { AppContext, AvailableFeature, OrganizationType, PreflightStatus } from '../types'
import { organizationLogic } from './organizationLogic'

describe('organizationLogic', () => {
    let logic: ReturnType<typeof organizationLogic.build>

    it('shows the IP lockout warning returned by a successful save', async () => {
        initKeaTests()
        logic = organizationLogic()
        logic.mount()
        const warning = 'Your current IP address is not in this allowlist.'
        const warningToast = jest.spyOn(lemonToast, 'warning')

        await expectLogic(logic, () => {
            logic.actions.updateOrganizationSuccess(
                { ...MOCK_DEFAULT_ORGANIZATION, ip_restrictions_warning: warning },
                { ip_restrictions_enabled: true }
            )
        }).toFinishAllListeners()

        expect(warningToast).toHaveBeenCalledWith(warning)
        warningToast.mockRestore()
    })

    describe('if POSTHOG_APP_CONTEXT available', () => {
        beforeEach(() => {
            window.POSTHOG_APP_CONTEXT = { current_user: { organization: { id: 'WXYZ' } } } as unknown as AppContext
            initKeaTests()
            logic = organizationLogic()
            logic.mount()
        })

        it('loads organization from window', async () => {
            await expectLogic(logic).toNotHaveDispatchedActions(['loadCurrentOrganization'])
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            await expectLogic(logic).toMatchValues({
                currentOrganization: { id: 'WXYZ' },
            })
        })

        it('currentOrganizationId returns the id when loaded', async () => {
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            expect(logic.values.currentOrganizationId).toBe('WXYZ')
        })
    })

    describe('currentOrganizationId before load', () => {
        it('returns @current fallback when currentOrganization is null', () => {
            // Clear the user/organization context so currentOrganization starts as null
            window.POSTHOG_APP_CONTEXT = { current_user: null } as unknown as AppContext
            initKeaTests(false)
            logic = organizationLogic()
            logic.mount()
            expect(logic.values.currentOrganizationId).toBe('@current')
        })
    })

    describe('currentOrganizationProjectCount', () => {
        test.each([
            ['no teams', [], 0],
            ['one environment per project', [{ project_id: 1 }, { project_id: 2 }], 2],
            ['several environments in one project', [{ project_id: 1 }, { project_id: 1 }, { project_id: 2 }], 2],
            ['a demo project', [{ project_id: 1 }, { project_id: 3, is_demo: true }], 1],
        ])('counts distinct non-demo projects with %s', async (_, teams, expected) => {
            const organization = {
                ...MOCK_DEFAULT_ORGANIZATION,
                teams: teams.map((team, index) => ({ id: index + 1, is_demo: false, ...team })),
            }
            window.POSTHOG_APP_CONTEXT = { current_user: { organization } } as unknown as AppContext
            initKeaTests()
            logic = organizationLogic()
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            expect(logic.values.currentOrganizationProjectCount).toBe(expected)
        })
    })

    describe('projectCreationForbiddenReason', () => {
        const ADMIN_ONLY = 'You need to be an organization admin or above to create new projects.'
        const SELF_HOSTED =
            'Self-hosted PostHog includes one project per organization. Move to PostHog Cloud to use more projects.'

        test.each([
            [
                'self-hosted at the one-project limit',
                'self-hosted',
                OrganizationMembershipLevel.Admin,
                1,
                null,
                SELF_HOSTED,
            ],
            ['self-hosted with no projects yet', 'self-hosted', OrganizationMembershipLevel.Admin, 0, null, null],
            ['self-hosted with a projects licence', 'self-hosted', OrganizationMembershipLevel.Admin, 3, 6, null],
            ['self-hosted at a licensed limit', 'self-hosted', OrganizationMembershipLevel.Admin, 6, 6, null],
            ['self-hosted member at the limit', 'self-hosted', OrganizationMembershipLevel.Member, 1, null, ADMIN_ONLY],
            [
                'cloud at the plan limit, left to the upgrade modal',
                'cloud',
                OrganizationMembershipLevel.Admin,
                1,
                null,
                null,
            ],
            ['local dev at the plan limit', 'dev', OrganizationMembershipLevel.Admin, 1, null, null],
            ['before preflight loads', 'unloaded', OrganizationMembershipLevel.Admin, 1, null, null],
        ])('%s', async (_name, instance, membershipLevel, projectCount, projectsLimit, expected) => {
            const organization = {
                ...MOCK_DEFAULT_ORGANIZATION,
                membership_level: membershipLevel,
                teams: Array.from({ length: projectCount }, (_, index) => ({
                    id: index + 1,
                    project_id: index + 1,
                    is_demo: false,
                })),
                available_product_features:
                    projectsLimit === null
                        ? []
                        : [{ key: AvailableFeature.ORGANIZATIONS_PROJECTS, name: 'Projects', limit: projectsLimit }],
            } as unknown as OrganizationType
            initKeaTests(true, undefined, undefined, organization)
            logic = organizationLogic()
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            if (instance !== 'unloaded') {
                preflightLogic.actions.loadPreflightSuccess({
                    cloud: instance === 'cloud',
                    is_debug: instance === 'dev',
                    is_test: false,
                } as PreflightStatus)
            }

            expect(logic.values.projectCreationForbiddenReason).toBe(expected)
        })
    })

    describe('if POSTHOG_APP_CONTEXT is undefined', () => {
        // Should not happen in production, but the app should still not break.
        // We use initKeaTests(false) to set up the kea environment, then reset the context to undefined
        // so organizationLogic sees the real undefined case when it mounts.
        beforeEach(() => {
            initKeaTests(false)
            window.POSTHOG_APP_CONTEXT = undefined as unknown as AppContext
            logic = organizationLogic()
            logic.mount()
        })
        it('falls back to loading organization from API', async () => {
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganization', 'loadCurrentOrganizationSuccess'])
            await expectLogic(logic).toMatchValues({
                currentOrganization: { ...MOCK_DEFAULT_ORGANIZATION },
            })
        })
    })

    describe('if organization not in POSTHOG_APP_CONTEXT', () => {
        // In production POSTHOG_APP_CONTEXT is always present (server-rendered in posthog/templates/head.html),
        // but current_user is null for unauthenticated requests such as shared dashboards (see posthog/utils.py).
        // That is the real trigger for the async API load path.
        beforeEach(async () => {
            window.POSTHOG_APP_CONTEXT = { current_user: null } as unknown as AppContext
            initKeaTests()
            logic = organizationLogic()
            logic.mount()
        })
        it('loads organization from API', async () => {
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganization', 'loadCurrentOrganizationSuccess'])
            await expectLogic(logic).toMatchValues({
                currentOrganization: { ...MOCK_DEFAULT_ORGANIZATION },
            })
        })
    })
    describe('when a refresh of the organization fails', () => {
        const ORGANIZATION_WITH_TEAMS = {
            ...MOCK_DEFAULT_ORGANIZATION,
            teams: [
                { id: 1, name: 'Project one' },
                { id: 2, name: 'Project two' },
            ],
        } as unknown as OrganizationType

        beforeEach(() => {
            window.POSTHOG_APP_CONTEXT = {
                current_user: { organization: ORGANIZATION_WITH_TEAMS },
            } as unknown as AppContext
            initKeaTests()
            logic = organizationLogic()
            logic.mount()
        })

        it('keeps the organization it already has when the server errors', async () => {
            useMocks({ get: { '/api/organizations/@current': () => [500, { detail: 'nope' }] } })
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])

            logic.actions.loadCurrentOrganization()

            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            expect(logic.values.currentOrganization).toEqual(ORGANIZATION_WITH_TEAMS)
        })

        test.each([
            ['organization_deactivated', false],
            ['organization_pending_deletion', true],
        ])('refreshes blocked metadata through discovery for %s', async (code, pendingDeletion) => {
            const organization = {
                ...ORGANIZATION_WITH_TEAMS,
                is_active: false,
                is_pending_deletion: pendingDeletion,
                is_not_active_reason: 'An organization administrator must review billing.',
            }
            useMocks({
                get: {
                    '/api/organizations/@current': () => [403, { code }],
                    '/api/organizations/': ({ request }) =>
                        new URL(request.url).searchParams.get('offset') === '0'
                            ? [200, { results: [{ id: 'another-org' }], next: 'next-page' }]
                            : [200, { results: [organization], next: null }],
                },
            })
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])

            await expectLogic(logic, () => logic.actions.loadCurrentOrganization()).toFinishAllListeners()

            expect(logic.values.currentOrganization).toEqual(organization)
            expect(logic.values.currentOrganizationBlockPage).toBe(
                pendingDeletion ? '/organization-pending-deletion' : '/organization-deactivated'
            )
            expect(logic.values.isPathOpenWhileBlocked('/organization/billing')).toBe(!pendingDeletion)
        })

        it('drops the organization when the server says it is out of reach', async () => {
            useMocks({ get: { '/api/organizations/@current': () => [403, { detail: 'nope' }] } })
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])

            logic.actions.loadCurrentOrganization()

            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])
            expect(logic.values.currentOrganization).toBeNull()
        })
    })

    describe('redirecting away from a blocked organization', () => {
        const mountWith = (organization: Partial<OrganizationType>): void => {
            window.POSTHOG_APP_CONTEXT = {
                current_user: { organization: { id: 'WXYZ', ...organization } },
            } as unknown as AppContext
            initKeaTests()
            logic = organizationLogic()
            logic.mount()
        }

        test.each([
            ['deactivated keeps an invite link', { is_active: false }, '/signup/abc', true],
            ['deactivated keeps billing', { is_active: false }, '/organization/billing', true],
            ['deactivated keeps the Stripe return route', { is_active: false }, '/billing/authorization_status', true],
            ['deactivated keeps partner consent', { is_active: false }, '/agentic/authorize', true],
            [
                'deactivated keeps its own page under a project prefix',
                { is_active: false },
                '/project/1/organization-deactivated',
                true,
            ],
            ['deactivated drops the app', { is_active: false }, '/dashboard', false],
            ['pending deletion keeps an invite link', { is_pending_deletion: true }, '/signup/abc', true],
            ['pending deletion keeps partner consent', { is_pending_deletion: true }, '/agentic/authorize', true],
            ['pending deletion drops billing', { is_pending_deletion: true }, '/organization/billing', false],
        ])('%s', async (_name, organization, pathname, open) => {
            mountWith(organization as unknown as Partial<OrganizationType>)
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])

            expect(logic.values.isPathOpenWhileBlocked(pathname)).toBe(open)
        })

        test.each([
            ["another organization's project", [{ id: 1 }], true],
            ['a project the organization owns', [{ id: 424242 }], false],
            ['a project while the team list is unknown', undefined, false],
        ])('a link into %s leaves the organization: %s', async (_name, teams, leaves) => {
            mountWith({ is_active: false, teams } as unknown as Partial<OrganizationType>)
            await expectLogic(logic).toDispatchActions(['loadCurrentOrganizationSuccess'])

            expect(logic.values.isPathInAnotherOrganization('/project/424242/dashboard')).toBe(leaves)
        })
    })

    it('removes the create organization dialog from the URL before redirecting to onboarding', async () => {
        initKeaTests()
        logic = organizationLogic()
        logic.mount()
        const modalLogic = globalModalsLogic()
        modalLogic.mount()
        router.actions.push('/project/1/replay/home', { modal: 'create-organization' })
        expect(modalLogic.values.isCreateOrganizationModalShown).toBe(true)

        await expectLogic(logic, () => {
            logic.actions.createOrganizationSuccess(MOCK_DEFAULT_ORGANIZATION)
        }).toFinishAllListeners()

        expect(router.values.searchParams.modal).toBeUndefined()
        expect(modalLogic.values.isCreateOrganizationModalShown).toBe(false)
    })
})
