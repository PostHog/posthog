import type { Meta, StoryObj } from '@storybook/react'

import { useStorybookMocks } from '~/mocks/browser'

import { GitHubRoleMappings } from './GitHubRoleMappings'

const teams = [
    { slug: 'team-workflows', role: 'Workflows', mode: 'auto' },
    { slug: 'team-cymbal', role: 'Error Tracking', mode: 'proposed' },
    { slug: 'team-replay', role: 'Session Replay', mode: 'manual' },
    { slug: 'team-legacy', role: 'Legacy Infra', mode: 'auto' },
]

function Block({
    empty = false,
    failLoad = false,
    failedSync = false,
}: {
    empty?: boolean
    failLoad?: boolean
    failedSync?: boolean
}): JSX.Element {
    let syncStatus = failedSync ? 'failed' : 'idle'
    const roles = teams.map(({ slug, role }) => ({ id: slug, name: role }))
    const references = empty
        ? []
        : teams.map(({ slug, role, mode }, index) => ({
              id: `ref-${slug}`,
              provider: 'github',
              provider_organization_id: 'acme-org',
              provider_role_id: String(1001 + index),
              provider_role_slug: slug,
              provider_role_name: role,
              role: slug,
              sync_mode: mode,
              match_reason: null,
              orphaned_at: slug === 'team-legacy' ? '2026-06-15T03:23:00Z' : null,
              last_synced_at: '2026-06-15T03:23:00Z',
              created_at: '2026-06-01T00:00:00Z',
              updated_at: '2026-06-15T03:23:00Z',
              created_by: null,
          }))
    useStorybookMocks({
        get: {
            '/api/projects/:id/integrations/': {
                results: [
                    {
                        id: 701,
                        kind: 'github',
                        display_name: 'Acme Org',
                        config: {
                            account: { name: 'acme-org', type: 'Organization' },
                            permissions: { members: 'read' },
                        },
                    },
                ],
            },
            '/api/projects/:id/signals/github_identity/': () => [
                200,
                { count: 0, mappings: [], sync_status: syncStatus },
            ],
            '/api/organizations/:id/roles/options/': { results: roles },
            '/api/organizations/:id/role_external_references/': failLoad
                ? [500, { detail: 'Internal error' }]
                : { results: references },
        },
        post: {
            '/api/projects/:id/signals/github_identity/sync/': () => {
                syncStatus = 'succeeded'
                return [200, { sync_queued: true, skipped_missing_members_permission: false }]
            },
        },
    })
    return (
        <div className="max-w-3xl bg-surface-primary p-4">
            <GitHubRoleMappings />
        </div>
    )
}

const meta: Meta<typeof GitHubRoleMappings> = {
    title: 'Scenes-App/Inbox/GitHubRoleMappings',
    component: GitHubRoleMappings,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        mockDate: '2026-06-15T12:00:00Z',
        testOptions: {
            waitForSelector: 'text=@acme-org/team-workflows',
        },
    },
}
export default meta

type Story = StoryObj<typeof GitHubRoleMappings>

export const MappedProposedAndOrphaned: Story = { render: () => <Block /> }
export const EmptyNoMappingsYet: Story = {
    parameters: { testOptions: { waitForSelector: 'text=No GitHub teams mapped yet.' } },
    render: () => <Block empty />,
}
export const LoadError: Story = {
    parameters: { testOptions: { waitForSelector: "text=Couldn't load GitHub team role mappings." } },
    render: () => <Block failLoad />,
}

export const FailedSync: Story = {
    parameters: { testOptions: { waitForSelector: ['text=Retry sync', 'text=@acme-org/team-workflows'] } },
    render: () => <Block failedSync />,
}
