import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_USER } from 'lib/api.mock'

import { Meta, StoryObj } from '@storybook/react'

import { OrganizationMembershipLevel, STORYBOOK_FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import { MockSignature } from '~/mocks/utils'
import { AvailableFeature } from '~/types'

const MEMBER_GOVERNANCE = [{ key: AvailableFeature.MEMBER_GOVERNANCE, name: 'Member governance' }]

const meta: Meta = {
    component: App,
    title: 'Scenes-Other/Settings/Exclusive membership',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        featureFlags: STORYBOOK_FEATURE_FLAGS,
        pageUrl: urls.settings('organization-members', 'exclusive-membership'),
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/users/@me': () => [
                    200,
                    {
                        ...MOCK_DEFAULT_USER,
                        organization: {
                            ...MOCK_DEFAULT_USER.organization,
                            membership_level: OrganizationMembershipLevel.Admin,
                            available_product_features: MEMBER_GOVERNANCE,
                        },
                    },
                ],
                '/api/organizations/@current/': (): MockSignature => [
                    200,
                    {
                        ...MOCK_DEFAULT_ORGANIZATION,
                        membership_level: OrganizationMembershipLevel.Admin,
                        available_product_features: MEMBER_GOVERNANCE,
                        enforce_exclusive_membership: true,
                    },
                ],
                '/api/organizations/:id/notification_locks/': [],
                '/api/organizations/:id/members/in_other_organizations/': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 2,
                            uuid: '0198aaaa-0000-4000-8000-000000000002',
                            distinct_id: 'ada',
                            first_name: 'Ada',
                            last_name: 'Kowalski',
                            email: 'ada@example.com',
                            is_email_verified: true,
                            hedgehog_config: null,
                            role_at_organization: null,
                        },
                    ],
                },
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>
export const EnabledWithMembersInOtherOrganizations: Story = {}
