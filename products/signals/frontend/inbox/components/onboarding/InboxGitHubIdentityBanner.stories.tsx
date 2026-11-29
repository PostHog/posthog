import type { Meta, StoryObj } from '@storybook/react'

import { useStorybookMocks } from '~/mocks/browser'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { InboxGitHubIdentityBanner } from './InboxGitHubIdentityBanner'

const PROPOSED_SELF_MAPPING: GitHubMemberMappingApi = {
    id: '018f0000-0000-7000-8000-000000000501',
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
    reason: 'Recent commits in products/error_tracking match your PostHog activity.',
    last_evaluated_at: '2024-03-20T10:00:00Z',
    updated_at: '2024-03-20T10:00:00Z',
}

function Block({ widthClass = 'w-[44rem]' }: { widthClass?: string }): JSX.Element {
    useStorybookMocks({
        get: {
            '/api/projects/:team_id/signals/github_identity/pending_self/': { mapping: PROPOSED_SELF_MAPPING },
        },
    })
    return (
        <div className={`${widthClass} max-w-full bg-surface-primary py-2`}>
            <InboxGitHubIdentityBanner />
        </div>
    )
}

const meta: Meta = {
    title: 'Scenes-App/Inbox/InboxGitHubIdentityBanner',
    component: InboxGitHubIdentityBanner,
    parameters: {
        layout: 'centered',
        viewMode: 'story',
        mockDate: '2024-03-20',
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj

export const ProposedAccountPrompt: Story = {
    render: () => <Block />,
}

export const NarrowBanner: Story = {
    render: () => <Block widthClass="w-[32.5rem]" />,
}
