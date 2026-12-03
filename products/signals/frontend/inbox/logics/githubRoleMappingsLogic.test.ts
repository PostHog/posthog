/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { RoleExternalReferenceApi } from 'products/integrations/frontend/generated/api.schemas'

import { buildGitHubRoleMappingRows, githubRoleMappingsLogic, parseGitHubTeamInput } from './githubRoleMappingsLogic'

function makeReference(overrides: Partial<RoleExternalReferenceApi> = {}): RoleExternalReferenceApi {
    return {
        id: 'ref-1',
        provider: 'github',
        provider_organization_id: 'posthog',
        provider_role_id: '1001',
        provider_role_slug: 'team-cymbal',
        provider_role_name: 'Team Cymbal',
        role: 'role-1',
        sync_mode: 'proposed',
        role_created_by_sync: false,
        match_reason: 'Owns products/error_tracking.',
        orphaned_at: null,
        last_synced_at: '2026-06-15T03:23:00Z',
        created_at: '2026-06-01T00:00:00Z',
        created_by: {
            type: 'human',
            id: 1,
            uuid: '018f0000-0000-7000-8000-000000000001',
            distinct_id: 'user-1',
            first_name: 'Ada',
            email: 'ada@example.com',
            hedgehog_config: null,
        },
        ...overrides,
    }
}

describe('githubRoleMappingsLogic', () => {
    describe('parseGitHubTeamInput', () => {
        test.each([
            [
                '@PostHog/Team-Cymbal',
                null,
                { providerOrganizationId: 'posthog', teamSlug: 'team-cymbal', handle: '@posthog/team-cymbal' },
            ],
            [
                'posthog/workflows',
                null,
                { providerOrganizationId: 'posthog', teamSlug: 'workflows', handle: '@posthog/workflows' },
            ],
            [
                'team-cymbal',
                'PostHog',
                { providerOrganizationId: 'posthog', teamSlug: 'team-cymbal', handle: '@posthog/team-cymbal' },
            ],
            ['team-cymbal', null, null],
            ['@posthog/a/b', 'posthog', null],
            ['@@posthog/team', 'posthog', null],
            ['', 'posthog', null],
        ])('parses %p with default org %p', (raw, defaultOrg, expected) => {
            expect(parseGitHubTeamInput(raw, defaultOrg)).toEqual(expected)
        })
    })

    describe('buildGitHubRoleMappingRows', () => {
        it('sorts active rows alphabetically ahead of orphaned references', () => {
            const rows = buildGitHubRoleMappingRows([
                makeReference({
                    id: 'ref-orphaned',
                    provider_role_slug: 'alpha',
                    orphaned_at: '2026-06-15T03:23:00Z',
                }),
                makeReference({ id: 'ref-zeta', provider_role_slug: 'zeta' }),
                makeReference({ id: 'ref-beta', provider_role_slug: 'beta' }),
            ])
            expect(rows.map((row) => [row.key, row.handle])).toEqual([
                ['ref-beta', '@posthog/beta'],
                ['ref-zeta', '@posthog/zeta'],
                ['ref-orphaned', '@posthog/alpha'],
            ])
        })
    })

    describe('mounted logic interactions', () => {
        let appliedPayloads: unknown[] = []
        let createdPayloads: unknown[] = []
        let deletedIds: string[] = []
        let syncInProgress = false

        beforeEach(() => {
            appliedPayloads = []
            createdPayloads = []
            deletedIds = []
            syncInProgress = false
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/github_identity/': () => [
                        200,
                        {
                            mappings: [],
                            sync_in_progress: syncInProgress,
                        },
                    ],
                    '/api/projects/:team_id/integrations/': {
                        count: 1,
                        results: [
                            {
                                id: 1,
                                kind: 'github',
                                display_name: 'PostHog',
                                config: { account: { name: 'posthog', type: 'Organization' } },
                            },
                        ],
                    },
                    '/api/organizations/:id/roles/': {
                        count: 2,
                        results: [
                            {
                                id: 'role-1',
                                name: 'Error Tracking',
                                members: [],
                                created_at: '2026-06-01T00:00:00Z',
                                created_by: null,
                            },
                            {
                                id: 'role-2',
                                name: 'Workflows',
                                members: [],
                                created_at: '2026-06-01T00:00:00Z',
                                created_by: null,
                            },
                        ],
                    },
                    '/api/organizations/:id/role_external_references/': {
                        count: 1,
                        results: [makeReference()],
                    },
                },
                post: {
                    '/api/projects/:team_id/signals/github_identity/sync/': () => [
                        200,
                        {
                            verified_members: 2,
                            proposed_members: 0,
                            created_roles: 0,
                            updated_roles: 0,
                            proposed_roles: 0,
                            orphaned_references: 0,
                            skipped_missing_members_permission: false,
                            sync_queued: true,
                        },
                    ],
                    '/api/projects/:team_id/signals/github_identity/apply_role_sync/': async ({ request }) => {
                        const body = (await request.json()) as { reference_id: string; mode: string }
                        appliedPayloads.push(body)
                        return [
                            200,
                            {
                                id: 'ref-1',
                                provider: 'github',
                                provider_organization_id: 'posthog',
                                provider_role_id: '1001',
                                provider_role_slug: 'team-cymbal',
                                provider_role_name: 'Team Cymbal',
                                role_id: 'role-1',
                                role_name: 'Error Tracking',
                                sync_mode: body.mode === 'auto' ? 'auto' : 'manual',
                                role_created_by_sync: false,
                                match_reason: null,
                                orphaned_at: null,
                                last_synced_at: '2026-06-15T12:00:00Z',
                            },
                        ]
                    },
                    '/api/organizations/:id/role_external_references/': async ({ request }) => {
                        const body = (await request.json()) as {
                            provider_organization_id: string
                            provider_role_id: string
                            provider_role_slug: string
                            provider_role_name: string
                            role: string
                        }
                        createdPayloads.push(body)
                        return [
                            201,
                            makeReference({
                                id: 'ref-created',
                                provider_organization_id: body.provider_organization_id,
                                provider_role_id: body.provider_role_id,
                                provider_role_slug: body.provider_role_slug,
                                provider_role_name: body.provider_role_name,
                                role: body.role,
                                sync_mode: 'manual',
                                match_reason: null,
                            }),
                        ]
                    },
                },
                delete: {
                    '/api/organizations/:id/role_external_references/:ref_id/': ({ params }) => {
                        deletedIds.push(String(params.ref_id))
                        return [204, null]
                    },
                },
            })
            initKeaTests()
        })

        it('applies proposed role sync mode, adds manual mappings, and unlinks references', async () => {
            const logic = githubRoleMappingsLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.rows).toHaveLength(1)
            expect(logic.values.rows[0].reference.sync_mode).toBe('proposed')

            logic.actions.applyReferenceSync(logic.values.rows[0], 'auto')
            await expectLogic(logic).toFinishAllListeners()
            expect(appliedPayloads).toEqual([{ reference_id: 'ref-1', mode: 'auto' }])
            expect(logic.values.rows[0].reference.sync_mode).toBe('auto')

            logic.actions.setDraftTeamHandle('@posthog/team-workflows')
            logic.actions.setDraftRoleId('role-2')
            logic.actions.addManualMapping()
            await expectLogic(logic).toFinishAllListeners()
            expect(createdPayloads).toHaveLength(1)
            expect(logic.values.rows.map((row) => row.handle)).toEqual([
                '@posthog/team-cymbal',
                '@posthog/team-workflows',
            ])
            expect(logic.values.draftTeamHandle).toBe('')

            const createdRow = logic.values.rows.find((row) => row.key === 'ref-created')!
            logic.actions.setTeamRole(createdRow, null)
            await expectLogic(logic).toFinishAllListeners()
            expect(deletedIds).toEqual(['ref-created'])
            expect(logic.values.rows).toHaveLength(1)

            syncInProgress = true
            logic.actions.syncGithubTeams()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.backgroundSyncActive).toBe(true)

            syncInProgress = false
            logic.actions.pollBackgroundSync()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.backgroundSyncActive).toBe(false)
        })
    })
})
