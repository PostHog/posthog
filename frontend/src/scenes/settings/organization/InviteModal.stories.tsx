import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM, MOCK_DEFAULT_USER } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { waitFor } from '@testing-library/react'

import { OrganizationMembershipLevel } from 'lib/constants'
import { inviteLogic } from 'lib/logic/inviteLogic'

import { mswDecorator } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'
import { AccessControlLevel, AvailableFeature } from '~/types'

import { InviteModal } from './InviteModal'

const PRIVATE_PROJECT_ID = 998
const DASHBOARD_ID = 1

const organization = {
    ...MOCK_DEFAULT_ORGANIZATION,
    membership_level: OrganizationMembershipLevel.Admin,
    teams: [MOCK_DEFAULT_TEAM, { ...MOCK_DEFAULT_TEAM, id: PRIVATE_PROJECT_ID, name: 'Payments (private)' }],
    available_product_features: [{ key: AvailableFeature.ACCESS_CONTROL, name: 'Access control' }],
}

async function openFromDashboardSharing(): Promise<void> {
    await waitFor(() => {
        if (!inviteLogic.isMounted() || !inviteLogic.values.accessControlAvailable) {
            throw new Error('Waiting for the invite logic and the current user')
        }
    })
    inviteLogic.actions.showInviteModal('dashboard_sharing', DASHBOARD_ID)
    inviteLogic.actions.updateInviteAtIndex({ target_email: 'jane@example.com', first_name: 'Jane', isValid: true }, 0)
    await waitFor(() => {
        const { projectAccessControlsLoading, dashboardAccessControlsLoading, inviteDashboardAccess } =
            inviteLogic.values
        if (projectAccessControlsLoading || dashboardAccessControlsLoading || inviteDashboardAccess === 'unknown') {
            throw new Error('Waiting for the access rules')
        }
    })
}

const meta: Meta<typeof InviteModal> = {
    title: 'Scenes-App/Settings/Organization/Invite from dashboard sharing',
    component: InviteModal,
    render: () => <InviteModal isOpen onClose={() => {}} />,
    parameters: {
        testOptions: {
            snapshotTargetSelector: '.LemonModal',
            waitForSelector: '[data-attr="invite-access-overview"]',
        },
    },
    decorators: [
        mswDecorator({
            get: {
                '/_preflight': { ...preflightJson, email_service_available: true },
                '/api/users/@me/': {
                    ...MOCK_DEFAULT_USER,
                    organization: { ...MOCK_DEFAULT_USER.organization, ...organization },
                },
                '/api/organizations/@current/': organization,
                '/api/projects/:project_id/access_controls': (req) => [
                    200,
                    {
                        access_controls: [
                            {
                                resource: 'project',
                                organization_member: null,
                                role: null,
                                access_level: Number(req.params.project_id) === PRIVATE_PROJECT_ID ? 'none' : 'member',
                            },
                        ],
                        default_access_level: 'admin',
                    },
                ],
                '/api/projects/:project_id/dashboards/:dashboard_id/access_controls': {
                    access_controls: [],
                    inherited_access: { access_level: 'viewer' },
                },
            },
        }),
    ],
}
export default meta

type Story = StoryObj<typeof meta>

export const AccessDefaults: Story = {
    play: openFromDashboardSharing,
}

export const ChangeAccess: Story = {
    parameters: {
        testOptions: {
            snapshotTargetSelector: '.LemonModal',
            waitForSelector: '[data-attr="invite-access-open-dashboard-access-control"]',
        },
    },
    play: async () => {
        await openFromDashboardSharing()
        const changeButton = await waitFor(() => {
            const button = document.querySelector<HTMLButtonElement>('[data-attr="invite-access-change"]')
            if (!button) {
                throw new Error('Waiting for the access line')
            }
            return button
        })
        changeButton.click()
        inviteLogic.actions.addProjectAccess(0, PRIVATE_PROJECT_ID, AccessControlLevel.Member)
    },
}
