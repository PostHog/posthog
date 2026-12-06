import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'

import { FEATURE_FLAGS, STORYBOOK_FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'
import preflightJson from '~/mocks/fixtures/_preflight.json'

import { SettingSectionId } from '../types'
import { SETTINGS_STORY_TEST_OPTIONS, SettingsStoryApp } from './SettingsStoryApp'
import { withTodayRailNav } from './withTodayRailNav'

interface StoryProps {
    sectionId: SettingSectionId
}

type Story = StoryObj<(props: StoryProps) => JSX.Element>
const meta: Meta<(props: StoryProps) => JSX.Element> = {
    title: 'Scenes-App/Settings/Organization',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-05-25',
        featureFlags: STORYBOOK_FEATURE_FLAGS,
        testOptions: SETTINGS_STORY_TEST_OPTIONS,
    },
    decorators: [
        mswDecorator({
            get: {
                '/_preflight': {
                    ...preflightJson,
                    cloud: true,
                    realm: 'cloud',
                },
                '/api/projects/:id/integrations': { results: [] },
                '/api/organizations/:id/integrations': { results: [] },
                '/api/organizations/:id/domains': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 'verified-domain',
                            domain: 'example.com',
                            is_verified: true,
                            verified_at: '2023-05-01T00:00:00Z',
                            verification_challenge: 'challenge',
                            jit_provisioning_enabled: true,
                            sso_enforcement: 'saml',
                            scim_base_url: 'https://app.posthog.com/scim/v2/idp-config',
                        },
                    ],
                },
                '/api/organizations/:id/identity_provider_configs': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 'idp-config',
                            config_scope: null,
                            domain_scope: 'selected',
                            organization_domain_ids: ['verified-domain'],
                            has_saml: true,
                            has_scim: true,
                            has_id_jag: true,
                        },
                    ],
                },
                // One member with a rule already saved and one without, so the member
                // notifications section renders both states of the control.
                '/api/organizations/:id/notification_locks/': [
                    {
                        user_id: 1,
                        uuid: '0198aaaa-0000-4000-8000-000000000001',
                        first_name: 'Ada',
                        last_name: 'Kowalski',
                        email: 'ada@example.com',
                        organization_membership_level: 1,
                        editable: true,
                        locks: [
                            {
                                setting: 'pipeline_notifications_disabled',
                                scope_id: String(MOCK_DEFAULT_TEAM.id),
                                locked_value: false,
                            },
                        ],
                    },
                    {
                        user_id: 2,
                        uuid: '0198aaaa-0000-4000-8000-000000000002',
                        first_name: 'Grace',
                        last_name: 'Osei',
                        email: 'grace@example.com',
                        organization_membership_level: 15,
                        editable: false,
                        locks: [],
                    },
                ],
                '/api/organizations/:organization_id/desktop_beta_terms/': {
                    is_desktop_beta_terms_accepted: false,
                },
                '/api/environments/:team_id/conversations/': { results: [] },
                '/api/user_home_settings/@me/': {},
                '/api/organizations/:organization_id/proxy_records': {
                    results: [
                        {
                            id: 'proxy-1',
                            domain: 't.example.com',
                            status: 'valid',
                            target_cname: 't-example-com.proxy.posthog.cc',
                        },
                    ],
                    max_proxy_records: 2,
                },
                // One bound token and one left over from before URL binding, so the story
                // covers the warning banner and the "Not verifying" cell as well as the
                // ordinary row.
                '/api/organizations/:organization_id/cimd_verification_tokens/': {
                    count: 2,
                    next: null,
                    previous: null,
                    results: [
                        {
                            id: 'b7d3a1c2-0000-4000-8000-000000000001',
                            label: 'Production CIMD partner',
                            cimd_url: 'https://partner.example.com/.well-known/oauth-client-metadata.json',
                            mask_value: 'phvt...4f2a',
                            created_by: null,
                            created_at: '2023-05-20T10:00:00Z',
                            last_used_at: '2023-05-24T18:30:00Z',
                        },
                        {
                            id: 'b7d3a1c2-0000-4000-8000-000000000002',
                            label: 'Legacy token',
                            cimd_url: null,
                            mask_value: 'phvt...9c11',
                            created_by: null,
                            created_at: '2023-04-02T09:15:00Z',
                            last_used_at: null,
                        },
                    ],
                },
            },
            patch: {
                '/api/projects/:id': async ({ request }) => {
                    // bounce the setting back as is
                    const newTeamSettings = { ...MOCK_DEFAULT_TEAM, ...((await request.json()) as object) }
                    return [200, newTeamSettings]
                },
            },
            post: {
                '/api/organizations/:organization_id/desktop_beta_terms/': {
                    is_desktop_beta_terms_accepted: true,
                },
            },
        }),
    ],
    render: ({ sectionId }: StoryProps) => <SettingsStoryApp sectionId={sectionId} />,
}
export default meta

// -- Organization --

export const SettingsOrganizationDetails: Story = { args: { sectionId: 'organization-details' } }

export const SettingsOrganizationDetailsQuill: Story = withTodayRailNav(SettingsOrganizationDetails)

// A saved notice shows both the banner every member sees and the filled-in form with its preview.
// The scene menu bar replaces the notice area, so it is off here to render the banner.
export const SettingsOrganizationDetailsWithMemberNotice: Story = {
    args: { sectionId: 'organization-details' },
    parameters: {
        featureFlags: STORYBOOK_FEATURE_FLAGS.filter((flag) => flag !== FEATURE_FLAGS.SCENE_MENU_BAR),
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/organizations/@current/': {
                    ...MOCK_DEFAULT_ORGANIZATION,
                    member_notice: {
                        message:
                            'We collect <b>usage data</b> from this workspace to meet our compliance obligations. <a href="https://intranet.example.com/data-policy">Read our data policy</a> to learn how we use it.',
                        action: { label: 'Open privacy portal', url: 'https://privacy.example.com' },
                    },
                },
            },
        }),
    ],
}

export const SettingsOrganizationMembers: Story = { args: { sectionId: 'organization-members' } }

export const SettingsOrganizationMembersQuill: Story = withTodayRailNav(SettingsOrganizationMembers)

export const SettingsOrganizationServiceAccounts: Story = {
    args: { sectionId: 'organization-service-accounts' },
    parameters: {
        testOptions: {
            waitForSelector: ['[data-attr="settings-story-ready"]', 'text=Build runner'],
        },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:project_id/wizard/scans/detected_sources/': [],
                '/api/organizations/:organization_id/service_accounts/': {
                    results: [
                        {
                            id: '11111111-1111-4111-8111-111111111111',
                            name: 'Build runner',
                            user: {
                                id: 2,
                                uuid: '22222222-2222-4222-8222-222222222222',
                                type: 'service_account',
                                first_name: 'Build runner',
                                email: 'user-22222222-2222-4222-8222-222222222222@service.posthog.com',
                                hedgehog_config: null,
                            },
                            is_active: true,
                            created_at: '2023-05-20T00:00:00Z',
                        },
                    ],
                    next: null,
                },
            },
            post: {
                '/api/projects/:project_id/file_system/home_folder/': { id: 'home', path: 'Users/Example' },
            },
        }),
    ],
}

export const SettingsOrganizationServiceAccountsQuill: Story = withTodayRailNav(SettingsOrganizationServiceAccounts)

export const SettingsOrganizationRoles: Story = { args: { sectionId: 'organization-roles' } }

export const SettingsOrganizationRolesQuill: Story = withTodayRailNav(SettingsOrganizationRoles)

export const SettingsOrganizationAuthentication: Story = { args: { sectionId: 'organization-authentication' } }

export const SettingsOrganizationAuthenticationQuill: Story = withTodayRailNav(SettingsOrganizationAuthentication)

export const SettingsOrganizationProxy: Story = { args: { sectionId: 'organization-proxy' } }

export const SettingsOrganizationProxyQuill: Story = withTodayRailNav(SettingsOrganizationProxy)

export const SettingsOrganizationDangerZone: Story = { args: { sectionId: 'organization-danger-zone' } }

export const SettingsOrganizationDangerZoneQuill: Story = withTodayRailNav(SettingsOrganizationDangerZone)

export const SettingsOrganizationBilling: Story = { args: { sectionId: 'organization-billing' } }

export const SettingsOrganizationStartupProgram: Story = { args: { sectionId: 'organization-startup-program' } }

export const SettingsOrganizationCimdVerificationTokens: Story = {
    args: { sectionId: 'organization-cimd-verification-tokens' },
}

export const SettingsOrganizationCimdVerificationTokensQuill: Story = withTodayRailNav(
    SettingsOrganizationCimdVerificationTokens
)
