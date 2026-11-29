/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { OrganizationMembershipLevel } from 'lib/constants'
import { organizationLogic } from 'scenes/organizationLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { GitHubMemberMappingApi } from 'products/signals/frontend/generated/api.schemas'

import { githubMemberMappingsLogic, parseGitHubLoginInput } from './githubMemberMappingsLogic'
import { inboxPendingGitHubIdentityLogic } from './inboxPendingGitHubIdentityLogic'

const MEMBERS = [
    {
        id: '018f0000-0000-7000-8000-000000000301',
        level: OrganizationMembershipLevel.Admin,
        joined_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        last_login: '2026-03-20T09:00:00Z',
        is_2fa_enabled: true,
        has_social_auth: false,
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
        joined_at: '2026-01-05T00:00:00Z',
        updated_at: '2026-01-05T00:00:00Z',
        last_login: '2026-03-20T08:00:00Z',
        is_2fa_enabled: false,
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
]

function makeMapping(overrides: Partial<GitHubMemberMappingApi>): GitHubMemberMappingApi {
    return {
        id: '018f0000-0000-7000-8000-000000000401',
        organization_member_id: MEMBERS[0].id,
        user_id: MEMBERS[0].user.id,
        user_uuid: MEMBERS[0].user.uuid,
        user_email: MEMBERS[0].user.email,
        user_first_name: MEMBERS[0].user.first_name,
        user_last_name: MEMBERS[0].user.last_name,
        github_login: 'ada-lovelace',
        github_user_id: 1001,
        status: 'proposed',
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
    organization_member_id: MEMBERS[1].id,
    user_id: MEMBERS[1].user.id,
    user_uuid: MEMBERS[1].user.uuid,
    user_email: MEMBERS[1].user.email,
    user_first_name: MEMBERS[1].user.first_name,
    user_last_name: MEMBERS[1].user.last_name,
    github_login: 'ghopper',
})

describe('githubMemberMappingsLogic', () => {
    let settingsLogic: ReturnType<typeof githubMemberMappingsLogic.build> | undefined
    let bannerLogic: ReturnType<typeof inboxPendingGitHubIdentityLogic.build> | undefined
    let capturedEvents: Array<{ event: string; props: Record<string, unknown> }>
    let failSelfConfirm: boolean

    beforeEach(() => {
        initKeaTests()
        capturedEvents = []
        failSelfConfirm = false
        ;(posthog.capture as jest.Mock).mockImplementation((event: string, props: Record<string, unknown>) => {
            capturedEvents.push({ event, props })
        })
        useMocks({
            get: {
                '/api/organizations/:organization_id/members/': { count: MEMBERS.length, results: MEMBERS, next: null },
                '/api/projects/:team_id/signals/github_identity/': { mappings: [PROPOSED_ADA, PROPOSED_GRACE] },
                '/api/projects/:team_id/signals/github_identity/pending_self/': { mapping: PROPOSED_GRACE },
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
                            confidence: 1,
                            reason: 'Manually linked by organization admin.',
                        }),
                    ]
                },
                '/api/projects/:team_id/signals/github_identity/:id/confirm/': ({ params }) => {
                    if (failSelfConfirm) {
                        return [500, { detail: 'Server error' }]
                    }
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
                    return [200, { ...base, status: 'confirmed', confidence: 1 }]
                },
                '/api/projects/:team_id/signals/github_identity/:id/reject/': ({ params }) => {
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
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
        organizationLogic.mount()
        if (organizationLogic.values.currentOrganization) {
            organizationLogic.actions.loadCurrentOrganizationSuccess({
                ...organizationLogic.values.currentOrganization,
                membership_level: OrganizationMembershipLevel.Admin,
            })
        }
    })

    afterEach(() => {
        settingsLogic?.unmount()
        bannerLogic?.unmount()
    })

    it('confirms proposals, removes rejected unmatched rows, adds manual links, and deletes mappings', async () => {
        settingsLogic = githubMemberMappingsLogic()
        settingsLogic.mount()
        await expectLogic(settingsLogic).toFinishAllListeners()

        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['ada-lovelace', 'ghopper'])

        settingsLogic.actions.confirmMapping(PROPOSED_ADA.id)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappings?.find((m) => m.id === PROPOSED_ADA.id)?.status).toEqual('confirmed')

        settingsLogic.actions.rejectMapping(PROPOSED_GRACE.id)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappings?.map((m) => m.github_login)).toEqual(['ada-lovelace'])

        settingsLogic.actions.setDraftGithubLogin('@Alan-Turing')
        settingsLogic.actions.setDraftMemberId(MEMBERS[1].id)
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
                expect.objectContaining({ setting: 'github_member_mapping_confirmed', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_rejected', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_saved', success: true }),
                expect.objectContaining({ setting: 'github_member_mapping_removed', success: true }),
            ])
        )
    })

    it('keeps pendingSelf intact on failure and clears it when confirmed or rejected from the banner', async () => {
        bannerLogic = inboxPendingGitHubIdentityLogic()
        bannerLogic.mount()
        await expectLogic(bannerLogic).toFinishAllListeners()

        expect(bannerLogic.values.pendingSelf?.github_login).toEqual('ghopper')

        failSelfConfirm = true
        bannerLogic.actions.confirmSelfMapping()
        await expectLogic(bannerLogic).toFinishAllListeners()
        expect(bannerLogic.values.pendingSelf?.github_login).toEqual('ghopper')
        expect(bannerLogic.values.responding).toBe(false)

        bannerLogic.actions.dismissSelfBanner(PROPOSED_GRACE.id)
        expect(bannerLogic.values.dismissedMappingIds).toEqual({ [PROPOSED_GRACE.id]: true })

        failSelfConfirm = false
        bannerLogic.actions.confirmSelfMapping()
        await expectLogic(bannerLogic).toFinishAllListeners()
        expect(bannerLogic.values.pendingSelf).toBeNull()
        expect(capturedEvents).toContainEqual({
            event: 'Inbox settings changed',
            props: expect.objectContaining({
                setting: 'github_member_mapping_confirmed',
                setting_scope: 'user',
                success: true,
            }),
        })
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
