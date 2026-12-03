import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_ORGANIZATION_MEMBER, MOCK_DEFAULT_USER } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'

import { OrganizationMembershipLevel } from 'lib/constants'

import { mswDecorator, useStorybookMocks } from '~/mocks/browser'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { GitHubMemberMappings } from './GitHubMemberMappings'

function mapping(
    id: number,
    firstName: string,
    lastName: string,
    githubLogin: string,
    status: GitHubMemberMappingApi['status']
): GitHubMemberMappingApi {
    return {
        id: `mapping-${id}`,
        organization_member_id: `member-${id}`,
        user_id: id,
        user_uuid: `user-${id}`,
        user_email: `${firstName.toLowerCase()}@example.com`,
        user_first_name: firstName,
        user_last_name: lastName,
        github_login: githubLogin,
        github_user_id: 10000 + id,
        status,
        role_sync_approved: status === 'verified',
        confidence: 1,
        reason: '',
        last_evaluated_at: '2024-03-20T10:00:00Z',
        updated_at: '2024-03-20T10:00:00Z',
    }
}

const MAPPINGS = [
    mapping(1, 'Ada', 'Lovelace', 'ada-lovelace', 'verified'),
    mapping(2, 'Grace', 'Hopper', 'ghopper-compiler', 'proposed'),
    mapping(3, 'Alan', 'Turing', 'aturing', 'confirmed'),
]

const MEMBERS = MAPPINGS.map((row) => ({
    ...MOCK_DEFAULT_ORGANIZATION_MEMBER,
    id: row.organization_member_id,
    user: {
        ...MOCK_DEFAULT_ORGANIZATION_MEMBER.user,
        id: row.user_id,
        uuid: row.user_uuid,
        email: row.user_email,
        first_name: row.user_first_name,
        last_name: row.user_last_name,
    },
}))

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
                : ({ request }) => {
                      const params = new URL(request.url).searchParams
                      const query = (params.get('search') ?? '').toLowerCase()
                      const matches = mappings.filter((row) =>
                          [row.github_login, row.user_email, row.user_first_name, row.user_last_name].some((value) =>
                              value?.toLowerCase().includes(query)
                          )
                      )
                      const offset = Number(params.get('offset'))
                      return [
                          200,
                          {
                              count: matches.length,
                              mappings: matches.slice(offset, offset + Number(params.get('limit'))),
                              sync_status: 'idle',
                          },
                      ]
                  },
        },
    })
    return (
        <div className={`${widthClass} mx-auto max-w-full rounded border border-primary bg-surface-primary p-4`}>
            <GitHubMemberMappings />
        </div>
    )
}

const meta: Meta = {
    title: 'Scenes-App/Inbox/GitHubMemberMappings',
    component: GitHubMemberMappings,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        mockDate: '2024-03-20',
        testOptions: { waitForSelector: 'text=@ada-lovelace' },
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
    parameters: { testOptions: { waitForSelector: 'text=No GitHub member mappings yet.' } },
    render: () => <Block mappings={[]} />,
}

export const LoadError: Story = {
    parameters: { testOptions: { waitForSelector: "text=Couldn't load GitHub member mappings." } },
    render: () => <Block failLoad />,
}

const memberOrganization = { ...MOCK_DEFAULT_ORGANIZATION, membership_level: OrganizationMembershipLevel.Member }

export const MemberReviewsOwnProposal: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/organizations/@current/': memberOrganization,
                '/api/users/@me/': { ...MOCK_DEFAULT_USER, organization: memberOrganization, uuid: 'user-2' },
            },
        }),
    ],
    parameters: { testOptions: { waitForSelector: 'text=Not me' } },
    render: () => <Block />,
}
