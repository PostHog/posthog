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
        match_reason: 'Owns products/error_tracking.',
        orphaned_at: null,
        last_synced_at: '2026-06-15T03:23:00Z',
        created_at: '2026-06-01T00:00:00Z',
        updated_at: '2026-06-15T03:23:00Z',
        created_by: null,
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
            expect(rows.map((row) => [row.id, row.handle])).toEqual([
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
        let reference: RoleExternalReferenceApi
        let syncStatus = 'idle'
        let pollErrors: number[]

        beforeEach(() => {
            appliedPayloads = []
            createdPayloads = []
            deletedIds = []
            syncStatus = 'idle'
            pollErrors = []
            reference = makeReference()
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/github_identity/': () => {
                        const error = pollErrors.shift()
                        return error
                            ? [error, { detail: 'Could not load mappings' }]
                            : [200, { count: 0, mappings: [], sync_status: syncStatus }]
                    },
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
                    '/api/organizations/:id/roles/options/': ({ request }) => [
                        200,
                        new URL(request.url).searchParams.get('offset') === '0'
                            ? { results: [{ id: 'role-1', name: 'Error Tracking' }], next: '?offset=1' }
                            : { results: [{ id: 'role-2', name: 'Workflows' }], next: null },
                    ],
                    '/api/organizations/:id/role_external_references/': () => [200, { results: [reference] }],
                },
                post: {
                    '/api/projects/:team_id/signals/github_identity/sync/': () => [
                        200,
                        {
                            skipped_missing_members_permission: false,
                            sync_queued: true,
                        },
                    ],
                    '/api/projects/:team_id/signals/github_identity/apply_role_sync/': async ({ request }) => {
                        const body = (await request.json()) as { reference_id: string; mode: string }
                        appliedPayloads.push(body)
                        reference = { ...reference, sync_mode: body.mode === 'auto' ? 'auto' : 'manual' }
                        return [204, null]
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
                                ...body,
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
            expect(logic.values.rows[0].sync_mode).toBe('proposed')
            expect(logic.values.roleOptions.map(({ value }) => value)).toEqual(['role-1', 'role-2'])

            logic.actions.applyReferenceSync(logic.values.rows[0], 'auto')
            await expectLogic(logic).toFinishAllListeners()
            expect(appliedPayloads).toEqual([{ reference_id: 'ref-1', mode: 'auto', updated_at: reference.updated_at }])
            expect(logic.values.rows[0].sync_mode).toBe('auto')

            logic.actions.setDraftTeamHandle('@posthog/1234')
            logic.actions.setDraftRoleId('role-2')
            logic.actions.addManualMapping()
            await expectLogic(logic).toFinishAllListeners()
            expect(createdPayloads).toEqual([
                expect.objectContaining({ provider_role_id: '@posthog/1234', provider_role_slug: '1234' }),
            ])
            expect(logic.values.rows.map((row) => row.handle)).toEqual(['@posthog/1234', '@posthog/team-cymbal'])
            expect(logic.values.draftTeamHandle).toBe('')

            const createdRow = logic.values.rows.find((row) => row.id === 'ref-created')!
            logic.actions.setTeamRole(createdRow, null)
            await expectLogic(logic).toFinishAllListeners()
            expect(deletedIds).toEqual(['ref-created'])
            expect(logic.values.rows).toHaveLength(1)

            logic.actions.syncGithubTeams()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.syncStatus).toBe('running')

            syncStatus = 'failed'
            logic.actions.pollBackgroundSync()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.syncStatus).toBe('failed')

            logic.actions.syncGithubTeams()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.syncStatus).toBe('running')
            pollErrors = [500]
            logic.actions.pollBackgroundSync()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.syncStatus).toBe('running')

            syncStatus = 'succeeded'
            reference = makeReference({ provider_role_slug: 'discovered' })
            pollErrors = [503]
            logic.actions.loadMappings()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.syncStatus).toBe('succeeded')
            expect(logic.values.rows[0].handle).toBe('@posthog/discovered')
        })
    })
})
