import type { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { GitHubRoleMappings } from './GitHubRoleMappings'

const mockRoles = [
    { id: 'role-cymbal', name: 'Error Tracking', members: [], created_at: '2026-06-01T00:00:00Z', created_by: null },
    { id: 'role-workflows', name: 'Workflows', members: [], created_at: '2026-06-01T00:00:00Z', created_by: null },
    { id: 'role-replay', name: 'Session Replay', members: [], created_at: '2026-06-01T00:00:00Z', created_by: null },
    { id: 'role-legacy', name: 'Legacy Infra', members: [], created_at: '2026-06-01T00:00:00Z', created_by: null },
]

const mockIntegrations = [
    {
        id: 701,
        kind: 'github',
        display_name: 'Acme Org',
        config: { account: { name: 'acme-org', type: 'Organization' }, permissions: { members: 'read' } },
        created_at: '2026-06-01T00:00:00Z',
        created_by: null,
        errors: '',
    },
]

const mockReferences = [
    {
        id: 'ref-auto',
        provider: 'github',
        provider_organization_id: 'acme-org',
        provider_role_id: '1001',
        provider_role_slug: 'team-workflows',
        provider_role_name: 'Workflows',
        role: 'role-workflows',
        sync_mode: 'auto',
        role_created_by_sync: true,
        match_reason: null,
        orphaned_at: null,
        last_synced_at: '2026-06-15T03:23:00Z',
        created_at: '2026-06-01T00:00:00Z',
        created_by: null,
    },
    {
        id: 'ref-proposed',
        provider: 'github',
        provider_organization_id: 'acme-org',
        provider_role_id: '1002',
        provider_role_slug: 'team-cymbal',
        provider_role_name: 'Team Cymbal',
        role: 'role-cymbal',
        sync_mode: 'proposed',
        role_created_by_sync: false,
        match_reason: 'Owns products/error_tracking and shares members with Error Tracking.',
        orphaned_at: null,
        last_synced_at: '2026-06-15T03:23:00Z',
        created_at: '2026-06-01T00:00:00Z',
        created_by: null,
    },
    {
        id: 'ref-manual',
        provider: 'github',
        provider_organization_id: 'acme-org',
        provider_role_id: '1003',
        provider_role_slug: 'team-replay',
        provider_role_name: 'Session Replay',
        role: 'role-replay',
        sync_mode: 'manual',
        role_created_by_sync: false,
        match_reason: null,
        orphaned_at: null,
        last_synced_at: '2026-06-14T12:00:00Z',
        created_at: '2026-06-01T00:00:00Z',
        created_by: null,
    },
    {
        id: 'ref-orphaned',
        provider: 'github',
        provider_organization_id: 'acme-org',
        provider_role_id: '1004',
        provider_role_slug: 'team-legacy',
        provider_role_name: 'Legacy Infra',
        role: 'role-legacy',
        sync_mode: 'auto',
        role_created_by_sync: true,
        match_reason: null,
        orphaned_at: '2026-06-15T03:23:00Z',
        last_synced_at: '2026-06-10T03:23:00Z',
        created_at: '2026-06-01T00:00:00Z',
        created_by: null,
    },
]

const meta: Meta<typeof GitHubRoleMappings> = {
    title: 'Scenes-App/Inbox/GitHubRoleMappings',
    component: GitHubRoleMappings,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        mockDate: '2026-06-15T12:00:00Z',
        testOptions: {
            snapshotBrowsers: [],
        },
    },
    render: () => (
        <div className="max-w-3xl bg-surface-primary p-4">
            <GitHubRoleMappings />
        </div>
    ),
}
export default meta

type Story = StoryObj<typeof GitHubRoleMappings>

export const MappedProposedAndOrphaned: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/integrations/': { count: 1, results: mockIntegrations },
                '/api/organizations/:id/roles/': { count: mockRoles.length, results: mockRoles },
                '/api/organizations/:id/role_external_references/': {
                    count: mockReferences.length,
                    results: mockReferences,
                },
            },
        }),
    ],
}

export const EmptyNoMappingsYet: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/integrations/': { count: 1, results: mockIntegrations },
                '/api/organizations/:id/roles/': { count: mockRoles.length, results: mockRoles },
                '/api/organizations/:id/role_external_references/': { count: 0, results: [] },
            },
        }),
    ],
}

export const LoadError: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/integrations/': { count: 1, results: mockIntegrations },
                '/api/organizations/:id/roles/': () => [500, { detail: 'Internal error' }],
                '/api/organizations/:id/role_external_references/': () => [500, { detail: 'Internal error' }],
            },
        }),
    ],
}
