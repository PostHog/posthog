/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { waitFor } from '@testing-library/react'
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
    let serverMappings: GitHubMemberMappingApi[]
    let failConfirm: boolean

    beforeEach(() => {
        initKeaTests()
        capturedEvents = []
        reviewBodies = {}
        failConfirm = false
        serverMappings = [PROPOSED_ADA, PROPOSED_GRACE]
        ;(posthog.capture as jest.Mock).mockImplementation((event: string, props: Record<string, unknown>) => {
            capturedEvents.push({ event, props })
        })
        useMocks({
            get: {
                '/api/projects/:team_id/signals/github_identity/': ({ request }) => {
                    const params = new URL(request.url).searchParams
                    const search = params.get('search') ?? ''
                    const matches = serverMappings.filter((row) => row.github_login.includes(search))
                    const offset = Number(params.get('offset'))
                    return [
                        200,
                        {
                            mappings: matches.slice(offset, offset + Number(params.get('limit'))),
                            count: matches.length,
                            sync_status: 'idle',
                        },
                    ]
                },
            },
            post: {
                '/api/projects/:team_id/signals/github_identity/': async ({ request }) => {
                    const body = (await request.json()) as { github_login: string; organization_member_id: string }
                    const saved = makeMapping({
                        id: '018f0000-0000-7000-8000-000000000499',
                        github_login: body.github_login,
                        organization_member_id: body.organization_member_id,
                        status: 'confirmed',
                        role_sync_approved: true,
                        confidence: 1,
                        reason: 'Manually linked by organization admin.',
                    })
                    serverMappings.push(saved)
                    return [200, saved]
                },
                '/api/projects/:team_id/signals/github_identity/:id/confirm/': async ({ params, request }) => {
                    if (failConfirm) {
                        return [500, { detail: 'Server error' }]
                    }
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
                    reviewBodies.confirm = await request.json()
                    const saved = makeMapping({ ...base, status: 'confirmed', role_sync_approved: true, confidence: 1 })
                    serverMappings = serverMappings.map((row) => (row.id === base.id ? saved : row))
                    return [200, saved]
                },
                '/api/projects/:team_id/signals/github_identity/:id/reject/': async ({ params, request }) => {
                    const base = params.id === PROPOSED_GRACE.id ? PROPOSED_GRACE : PROPOSED_ADA
                    reviewBodies.reject = await request.json()
                    serverMappings = serverMappings.filter((row) => row.id !== base.id)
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
                '/api/projects/:team_id/signals/github_identity/:id/': ({ params }) => {
                    serverMappings = serverMappings.filter((row) => row.id !== params.id)
                    return [204, null]
                },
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

        expect(settingsLogic.values.mappingPage?.mappings.map((m) => m.github_login)).toEqual([
            'ada-lovelace',
            'ghopper',
        ])

        failConfirm = true
        settingsLogic.actions.reviewMapping(PROPOSED_ADA, 'confirm')
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappingPage?.mappings.find((m) => m.id === PROPOSED_ADA.id)?.status).toEqual(
            'proposed'
        )
        expect(settingsLogic.values.savingMappingIds).toEqual({})

        failConfirm = false
        settingsLogic.actions.reviewMapping(PROPOSED_ADA, 'confirm')
        settingsLogic.actions.reviewMapping(PROPOSED_GRACE, 'reject')
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(reviewBodies).toEqual({
            confirm: { organization_member_id: PROPOSED_ADA.organization_member_id },
            reject: { organization_member_id: PROPOSED_GRACE.organization_member_id },
        })
        expect(settingsLogic.values.mappingPage?.mappings.find((m) => m.id === PROPOSED_ADA.id)).toMatchObject({
            status: 'confirmed',
            role_sync_approved: true,
        })
        expect(settingsLogic.values.mappingPage?.mappings.map((m) => m.github_login)).toEqual(['ada-lovelace'])

        settingsLogic.actions.setDraftGithubLogin('@Alan-Turing')
        settingsLogic.actions.setDraftMemberId('member-grace')
        settingsLogic.actions.addManualMemberMapping()
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.draftGithubLogin).toEqual('')
        expect(settingsLogic.values.mappingPage?.mappings.map((m) => m.github_login)).toEqual([
            'ada-lovelace',
            'alan-turing',
        ])

        const adaRow = settingsLogic.values.mappingPage!.mappings.find((m) => m.id === PROPOSED_ADA.id)!
        settingsLogic.actions.reassignMapping(adaRow, null)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappingPage?.mappings.map((m) => m.github_login)).toEqual(['alan-turing'])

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

    it('discards a delayed list response after confirming a mapping', async () => {
        let release!: () => void
        const delayed = new Promise<void>((resolve) => (release = resolve))
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/github_identity/': async () => {
                    requests++
                    if (requests === 1) {
                        await delayed
                        return [200, { count: 1, mappings: [PROPOSED_ADA], sync_status: 'idle' }]
                    }
                    return [
                        200,
                        { count: 1, mappings: [{ ...PROPOSED_ADA, status: 'confirmed' }], sync_status: 'idle' },
                    ]
                },
            },
        })
        settingsLogic = githubMemberMappingsLogic()
        settingsLogic.mount()
        try {
            await waitFor(() => expect(requests).toBe(1))
            await expectLogic(settingsLogic, () =>
                settingsLogic!.actions.reviewMapping(PROPOSED_ADA, 'confirm')
            ).toDispatchActions(['loadMappingsSuccess'])
        } finally {
            release()
        }
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappingPage?.mappings[0]?.status).toBe('confirmed')
    })

    it('reloads a committed deletion after a failed response without capturing the GitHub handle', async () => {
        let mappings = [PROPOSED_ADA]
        const message = 'Could not remove @ada-lovelace'
        useMocks({
            get: {
                '/api/projects/:team_id/signals/github_identity/': () => [
                    200,
                    { count: mappings.length, mappings, sync_status: 'idle' },
                ],
            },
            delete: {
                '/api/projects/:team_id/signals/github_identity/:id/': () => {
                    mappings = []
                    return [500, { detail: message }]
                },
            },
        })
        settingsLogic = githubMemberMappingsLogic()
        settingsLogic.mount()
        await expectLogic(settingsLogic).toFinishAllListeners()
        const wasLoaded = posthog.__loaded
        posthog.__loaded = true
        try {
            settingsLogic.actions.reassignMapping(PROPOSED_ADA, null)
            await expectLogic(settingsLogic).toFinishAllListeners()
            expect(settingsLogic.values.mappingPage?.mappings).toEqual([])
            const toastMessages = capturedEvents
                .filter(({ event }) => event === 'toast error')
                .map(({ props }) => props.message)
            expect(toastMessages).toEqual(["Couldn't update GitHub member mapping"])
        } finally {
            posthog.__loaded = wasLoaded
        }
    })

    it('pages and searches on the server and returns to a valid page after deleting its last row', async () => {
        serverMappings = Array.from({ length: 11 }, (_, i) =>
            makeMapping({ id: String(i), github_login: `member-${i}` })
        )
        settingsLogic = githubMemberMappingsLogic()
        settingsLogic.mount()
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappingPage?.mappings).toHaveLength(10)
        settingsLogic.actions.setPage(2)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.mappingPage?.mappings.map((row) => row.github_login)).toEqual(['member-10'])
        settingsLogic.actions.setSearch('member-7')
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.page).toBe(1)
        expect(settingsLogic.values.mappingPage).toMatchObject({ count: 1, mappings: [{ github_login: 'member-7' }] })
        settingsLogic.actions.setSearch('')
        await expectLogic(settingsLogic).toFinishAllListeners()
        settingsLogic.actions.setPage(2)
        await expectLogic(settingsLogic).toFinishAllListeners()
        settingsLogic.actions.reassignMapping(settingsLogic.values.mappingPage!.mappings[0], null)
        await expectLogic(settingsLogic).toFinishAllListeners()
        expect(settingsLogic.values.page).toBe(1)
        expect(settingsLogic.values.mappingPage?.count).toBe(10)
        expect(settingsLogic.values.mappingPage?.mappings).toHaveLength(10)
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
