/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { githubMemberMappingsLogic, parseGitHubLoginInput } from './githubMemberMappingsLogic'

function makeMapping(overrides: Partial<GitHubMemberMappingApi>): GitHubMemberMappingApi {
    return {
        id: '018f0000-0000-7000-8000-000000000401',
        organization_member_id: 'member-ada',
        user_id: 1,
        user_uuid: 'user-ada',
        user_email: 'ada@example.com',
        user_first_name: 'Ada',
        user_last_name: 'Lovelace',
        github_login: 'ada-lovelace',
        github_user_id: 1001,
        status: 'proposed',
        role_sync_approved: false,
        confidence: 0.95,
        reason: 'Commits in products/signals match Ada Lovelace activity.',
        last_evaluated_at: '2026-03-20T10:00:00Z',
        updated_at: '2026-03-20T10:00:00Z',
        ...overrides,
    }
}

const PROPOSED_ADA = makeMapping({})
const PROPOSED_GRACE = makeMapping({
    id: '018f0000-0000-7000-8000-000000000402',
    organization_member_id: 'member-grace',
    user_id: 2,
    user_uuid: 'user-grace',
    user_email: 'grace@example.com',
    user_first_name: 'Grace',
    user_last_name: 'Hopper',
    github_login: 'ghopper',
})

describe('githubMemberMappingsLogic', () => {
    let settingsLogic: ReturnType<typeof githubMemberMappingsLogic.build> | undefined
    let capturedEvents: Array<{ event: string; props: Record<string, unknown> }>
    let reviewBodies: Record<string, unknown>
    let failConfirm: boolean

    beforeEach(() => {
        initKeaTests()
        capturedEvents = []
        reviewBodies = {}
        failConfirm = false
        ;(posthog.capture as jest.Mock).mockImplementation((event: string, props: Record<string, unknown>) => {
            capturedEvents.push({ event, props })
        })
        useMocks({
            get: {
                '/api/projects/:team_id/signals/github_identity/': {
                    mappings: [PROPOSED_ADA, PROPOSED_GRACE],
                    sync_status: 'idle',
                },
            },
            post: {
                '/api/projects/:team_id/signals/github_identity/': async ({ request }) => {
                    const body = (await request.json()) as { github_login: string; organization_member_id: string }
                    return [
                        200,
                        makeMapping({
                            id: '018f0000-0000-7000-8000-000000000499',
                            github_login: body.github_login,
                            organization_member_id: body.organization_member_id,
                            status: 'confirmed',
                            role_sync_approved: true,
                            confidence: 1,
                            reason: 'Manually linked by organization admin.',
                        }),
                    ]
                },
                '/api/projects/:team_id/signals/github_identity/:id/confirm/': async ({ params, request }) => {
                    if (failConfirm) {
                        return [500, { detail: 'Server error' }]
                    }
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
                    reviewBodies.confirm = await request.json()
                    return [200, { ...base, status: 'confirmed', role_sync_approved: true, confidence: 1 }]
                },
                '/api/projects/:team_id/signals/github_identity/:id/reject/': async ({ params, request }) => {
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
                    reviewBodies.reject = await request.json()
                    return [
                        200,
                        {
                            ...base,
                            organization_member_id: null,
                            status: 'unmatched',
                            confidence: 0,
                        },
                    ]
                },
            },
            delete: {
                '/api/projects/:team_id/signals/github_identity/:id/': [204, null],
            },
        })
    })

    afterEach(() => {
        settingsLogic?.unmount()
    })

    it('confirms proposals, preserves proposed state on failure, removes rejected unmatched rows, adds manual links, and deletes mappings', async () => {
        settingsLogic = githubMemberMappingsLogic()
        settingsLogic.mount()
        await expectLogic(settingsLogic).toFinishAllListeners()

        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['ada-lovelace', 'ghopper'])

        failConfirm = true
        settingsLogic.actions.reviewMapping(PROPOSED_ADA, 'confirm')
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappings?.find((m) => m.id === PROPOSED_ADA.id)?.status).toEqual('proposed')
        expect(settingsLogic.values.savingMappingIds).toEqual({})

        failConfirm = false
        settingsLogic.actions.reviewMapping(PROPOSED_ADA, 'confirm')
        settingsLogic.actions.reviewMapping(PROPOSED_GRACE, 'reject')
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(reviewBodies).toEqual({
            confirm: { organization_member_id: PROPOSED_ADA.organization_member_id },
            reject: { organization_member_id: PROPOSED_GRACE.organization_member_id },
        })
        expect(settingsLogic.values.mappings?.find((m) => m.id === PROPOSED_ADA.id)).toMatchObject({
            status: 'confirmed',
            role_sync_approved: true,
        })
        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['ada-lovelace'])

        settingsLogic.actions.setDraftGithubLogin('@Alan-Turing')
        settingsLogic.actions.setDraftMemberId('member-grace')
        settingsLogic.actions.addManualMemberMapping()
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.draftGithubLogin).toEqual('')
        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['ada-lovelace', 'alan-turing'])

        const adaRow = settingsLogic.values.mappings!.find((m) => m.id === PROPOSED_ADA.id)!
        settingsLogic.actions.reassignMapping(adaRow, null)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['alan-turing'])

        expect(capturedEvents.filter((item) => item.event === 'Inbox settings changed').map((i) => i.props)).toEqual(
            expect.arrayContaining([
                expect.objectContaining({ setting: 'github_member_mapping_confirmed', success: false }),
                expect.objectContaining({ setting: 'github_member_mapping_confirmed', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_rejected', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_saved', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_removed', success: true }),
            ])
        )
    })

    it.each([
        ['@Octo-Cat', 'octo-cat'],
        ['  octocat  ', 'octocat'],
        ['a', 'a'],
        ['@bad-', null],
        ['-bad', null],
        ['@org/team', null],
        ['ada@example.com', null],
        ['', null],
    ])('parses GitHub login input (%s -> %s)', (input, expected) => {
        expect(parseGitHubLoginInput(input)).toEqual(expected)
    })
})
