import type { Meta, StoryObj } from '@storybook/react'

import { OrganizationMembershipLevel } from 'lib/constants'

import { useStorybookMocks } from '~/mocks/browser'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { GitHubMemberMappings } from './GitHubMemberMappings'

const GITHUB_INTEGRATION = {
    id: 1,
    kind: 'github',
    display_name: 'PostHog',
    config: {},
    created_at: '2024-01-01T00:00:00Z',
    errors: '',
}

const MEMBERS = [
    {
        id: '018f0000-0000-7000-8000-000000000301',
        level: OrganizationMembershipLevel.Admin,
        joined_at: '2024-01-01T00:00:00Z',
        updated_at: '2024-01-01T00:00:00Z',
        last_login: '2024-03-20T09:00:00Z',
        is_2fa_enabled: true,
        has_social_auth: true,
        user: {
            id: 1,
            uuid: '018f0000-0000-7000-8000-0000000000aa',
            distinct_id: 'ada-distinct-id',
            first_name: 'Ada',
            last_name: 'Lovelace',
            email: 'ada@example.com',
            hedgehog_config: null,
        },
    },
    {
        id: '018f0000-0000-7000-8000-000000000302',
        level: OrganizationMembershipLevel.Member,
        joined_at: '2024-01-05T00:00:00Z',
        updated_at: '2024-01-05T00:00:00Z',
        last_login: '2024-03-20T08:30:00Z',
        is_2fa_enabled: true,
        has_social_auth: false,
        user: {
            id: 2,
            uuid: '018f0000-0000-7000-8000-0000000000bb',
            distinct_id: 'grace-distinct-id',
            first_name: 'Grace',
            last_name: 'Hopper',
            email: 'grace@example.com',
            hedgehog_config: null,
        },
    },
    {
        id: '018f0000-0000-7000-8000-000000000303',
        level: OrganizationMembershipLevel.Member,
        joined_at: '2024-01-10T00:00:00Z',
        updated_at: '2024-01-10T00:00:00Z',
        last_login: '2024-03-19T18:00:00Z',
        is_2fa_enabled: false,
        has_social_auth: false,
        user: {
            id: 3,
            uuid: '018f0000-0000-7000-8000-0000000000cc',
            distinct_id: 'alan-distinct-id',
            first_name: 'Alan',
            last_name: 'Turing',
            email: 'alan@example.com',
            hedgehog_config: null,
        },
    },
]

const MAPPINGS: GitHubMemberMappingApi[] = [
    {
        id: '018f0000-0000-7000-8000-000000000401',
        organization_member_id: '018f0000-0000-7000-8000-000000000301',
        user_id: 1,
        user_uuid: '018f0000-0000-7000-8000-0000000000aa',
        user_email: 'ada@example.com',
        user_first_name: 'Ada',
        user_last_name: 'Lovelace',
        github_login: 'ada-lovelace',
        github_user_id: 10001,
        status: 'verified',
        confidence: 1,
        reason: 'Personal GitHub OAuth connection.',
        last_evaluated_at: '2024-03-20T10:00:00Z',
        updated_at: '2024-03-20T10:00:00Z',
    },
    {
        id: '018f0000-0000-7000-8000-000000000402',
        organization_member_id: '018f0000-0000-7000-8000-000000000302',
        user_id: 2,
        user_uuid: '018f0000-0000-7000-8000-0000000000bb',
        user_email: 'grace@example.com',
        user_first_name: 'Grace',
        user_last_name: 'Hopper',
        github_login: 'ghopper-compiler',
        github_user_id: 10002,
        status: 'proposed',
        confidence: 0.96,
        reason: 'Commits to products/error_tracking match Grace Hopper activity summary and GitHub display name.',
        last_evaluated_at: '2024-03-20T10:00:00Z',
        updated_at: '2024-03-20T10:00:00Z',
    },
    {
        id: '018f0000-0000-7000-8000-000000000403',
        organization_member_id: '018f0000-0000-7000-8000-000000000303',
        user_id: 3,
        user_uuid: '018f0000-0000-7000-8000-0000000000cc',
        user_email: 'alan@example.com',
        user_first_name: 'Alan',
        user_last_name: 'Turing',
        github_login: 'aturing',
        github_user_id: 10003,
        status: 'confirmed',
        confidence: 1,
        reason: 'Confirmed by organization admin.',
        last_evaluated_at: '2024-03-19T14:00:00Z',
        updated_at: '2024-03-19T14:00:00Z',
    },
]

function Block({
    mappings = MAPPINGS,
    failLoad = false,
    widthClass = 'w-[44rem]',
}: {
    mappings?: GitHubMemberMappingApi[]
    failLoad?: boolean
    widthClass?: string
}): JSX.Element {
    useStorybookMocks({
        get: {
            '/api/organizations/:organization_id/members/': { count: MEMBERS.length, results: MEMBERS, next: null },
            '/api/projects/:team_id/signals/github_identity/': failLoad
                ? [500, { detail: 'Server error' }]
                : { mappings },
            '/api/projects/:team_id/integrations/': { results: [GITHUB_INTEGRATION] },
        },
    })
    return (
        <div className={`${widthClass} max-w-full rounded border border-primary bg-surface-primary p-4`}>
            <GitHubMemberMappings />
        </div>
    )
}

const meta: Meta = {
    title: 'Scenes-App/Inbox/GitHubMemberMappings',
    component: GitHubMemberMappings,
    parameters: {
        layout: 'centered',
        viewMode: 'story',
        mockDate: '2024-03-20',
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj

export const VerifiedProposedAndConfirmed: Story = {
    render: () => <Block />,
}

export const NarrowContainer: Story = {
    // 520px scene width when the side panel is docked next to the nav sidebar on a 1280px window.
    render: () => <Block widthClass="w-[32.5rem]" />,
}

export const EmptyMappings: Story = {
    render: () => <Block mappings={[]} />,
}

export const LoadError: Story = {
    render: () => <Block failLoad />,
}
