import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import { decodeParams, router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'
import { timeSensitiveAuthenticationLogic } from 'lib/components/TimeSensitiveAuthentication/timeSensitiveAuthenticationLogic'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { apiStatusLogic } from 'lib/logic/apiStatusLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { scopeGroupsStartOpen } from 'lib/oauthScopeRows'
import { DEFAULT_OAUTH_SCOPES, type ScopeAccessLevel, scopeGroupLevel, scopeGroupTooltip } from 'lib/scopes'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import type { MockSignature } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { AppContext } from '~/types'

import { SETUP_STEP_TIMEOUT_MS, describeOAuthError, oauthAuthorizeLogic } from './oauthAuthorizeLogic'

// A real BroadcastChannel reaches every channel in the Jest worker, including pages that other test files left mounted.
jest.mock('lib/utils/accountChangeChannel', () => ({
    broadcastAccountChange: jest.fn(),
    listenForAccountChange: () => () => {},
}))

describe('oauthAuthorizeLogic', () => {
    let logic: ReturnType<typeof oauthAuthorizeLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/users/@me/': MOCK_DEFAULT_USER,
            },
        })
        initKeaTests()
        userLogic.mount()
        logic = oauthAuthorizeLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        delete (window as any).POSTHOG_APP_CONTEXT
    })

    const setAllScopeAccess = (level: ScopeAccessLevel): void =>
        logic.actions.setScopeGroupAccess(
            logic.values.scopeRows.map((row) => row.key),
            level
        )

    const effectiveScopesCases: { name: string; scopes: string[]; apply?: () => void; expected: string[] }[] = [
        {
            name: 'grants both halves of the pair for an object at write level',
            scopes: ['openid', 'feature_flag:read', 'feature_flag:write', 'insight:read'],
            expected: ['openid', 'feature_flag:read', 'feature_flag:write', 'insight:read'],
        },
        {
            name: 'keeps the write half alone when the read half was never requested',
            scopes: ['openid', 'feature_flag:write', 'insight:read'],
            expected: ['openid', 'feature_flag:write', 'insight:read'],
        },
        {
            name: 'downgrades every write scope to read with the list-wide read pick',
            scopes: ['openid', 'feature_flag:write', 'dashboard:write', 'query:read'],
            apply: () => setAllScopeAccess('read'),
            expected: ['openid', 'dashboard:read', 'feature_flag:read', 'query:read'],
        },
        {
            name: 'drops an object set to no access and keeps identity scopes',
            scopes: ['openid', 'email', 'feature_flag:write'],
            apply: () => logic.actions.setScopeAccess('feature_flag', 'none'),
            expected: ['openid', 'email'],
        },
        {
            name: 'drops every optional object with the list-wide no-access pick',
            scopes: ['openid', 'feature_flag:write', 'query:read'],
            apply: () => setAllScopeAccess('none'),
            expected: ['openid'],
        },
        {
            name: 'clamps the list-wide write pick to each requested ceiling',
            scopes: ['openid', 'feature_flag:write', 'query:read'],
            apply: () => {
                setAllScopeAccess('none')
                setAllScopeAccess('write')
            },
            expected: ['openid', 'feature_flag:write', 'query:read'],
        },
        {
            name: 'clamps a per-object write pick to read when only read was requested',
            scopes: ['openid', 'query:read'],
            apply: () => logic.actions.setScopeAccess('query', 'write'),
            expected: ['openid', 'query:read'],
        },
        {
            name: 'lets a per-object pick override a previous list-wide pick',
            scopes: ['openid', 'feature_flag:write', 'dashboard:write'],
            apply: () => {
                setAllScopeAccess('read')
                logic.actions.setScopeAccess('dashboard', 'write')
            },
            expected: ['openid', 'dashboard:write', 'feature_flag:read'],
        },
        {
            name: 'grants the wildcard unchanged at write level',
            scopes: ['openid', '*'],
            expected: ['openid', '*'],
        },
    ]

    it.each(effectiveScopesCases)('effectiveScopes $name', ({ scopes, apply, expected }) => {
        logic.actions.setScopes(scopes)
        apply?.()
        expect(logic.values.effectiveScopes).toEqual(expected)
    })

    it('expands the wildcard to read scopes when set to read level', () => {
        logic.actions.setScopes(['openid', '*'])
        logic.actions.setScopeAccess('*', 'read')
        const scopes = logic.values.effectiveScopes
        expect(scopes).toContain('openid')
        expect(scopes).toContain('feature_flag:read')
        expect(scopes).not.toContain('*')
        expect(scopes.some((scope) => scope.endsWith(':write'))).toBe(false)
        // Privileged/hidden objects are never grantable via /authorize; including them
        // would make the server reject the whole submit.
        expect(scopes).not.toContain('llm_gateway:read')
        expect(scopes).not.toContain('wizard_session:read')
        // metrics is OAuth-grantable, so the fallback keeps it.
        expect(scopes).toContain('metrics:read')
    })

    it('uses the server-computed read set when expanding the wildcard', () => {
        logic.actions.setScopes(['openid', '*'])
        logic.actions.loadOAuthApplicationSuccess({
            name: 'Test App',
            client_id: 'test-client',
            is_verified: true,
            logo_uri: null,
            wildcard_read_scopes: ['insight:read', 'batch_import:read'],
        })
        logic.actions.setScopeAccess('*', 'read')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'insight:read', 'batch_import:read'])
    })

    it('drops a scope when its object is set to no access and re-adds it when selected again', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write', 'insight:read'])
        logic.actions.setScopeAccess('feature_flag', 'none')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'insight:read'])
        logic.actions.setScopeAccess('feature_flag', 'write')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'feature_flag:write', 'insight:read'])
    })

    const scopeSourceCases: {
        name: string
        urlScope?: string
        resolution?: { scopes: string[]; was_defaulted: boolean }
        mcpConsent?: { is_mcp_resource: boolean; scopes: string[] }
        expected: string[]
    }[] = [
        {
            name: 'prefers the resolved set over the URL',
            urlScope: 'insight:read',
            resolution: { scopes: ['openid', 'insight:read', 'dashboard:write'], was_defaulted: false },
            expected: ['openid', 'insight:read', 'dashboard:write'],
        },
        {
            name: 'uses the resolved set when the client sent no scope',
            resolution: { scopes: ['openid', 'insight:write', 'query:read'], was_defaulted: true },
            expected: ['openid', 'insight:write', 'query:read'],
        },
        {
            name: 'narrows a defaulted request to the MCP set on an MCP resource',
            resolution: { scopes: ['openid', 'insight:write', 'query:read'], was_defaulted: true },
            mcpConsent: { is_mcp_resource: true, scopes: ['openid', 'query:read'] },
            expected: ['openid', 'query:read'],
        },
        {
            name: 'falls back to the identity scopes when the server resolved the request to nothing',
            urlScope: 'made:up other:junk',
            resolution: { scopes: [], was_defaulted: true },
            expected: DEFAULT_OAUTH_SCOPES,
        },
        {
            name: 'falls back to the URL when the server sent no resolution',
            urlScope: 'insight:read',
            expected: ['insight:read'],
        },
        {
            name: 'falls back to the identity scopes when neither the server nor the URL names one',
            expected: DEFAULT_OAUTH_SCOPES,
        },
    ]

    it.each(scopeSourceCases)('scope source $name', ({ urlScope, resolution, mcpConsent, expected }) => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            oauth_scope_resolution: resolution,
            oauth_mcp_consent: mcpConsent,
        } as AppContext
        const params = new URLSearchParams({
            client_id: 'test-client',
            redirect_uri: 'https://example.com/callback',
            response_type: 'code',
            ...(urlScope ? { scope: urlScope } : {}),
        })

        router.actions.push(`/oauth/authorize?${params.toString()}`)

        expect(logic.values.scopes).toEqual(expected)
    })

    const withRequiredScopes = (required_scopes: string[]): void => {
        logic.actions.loadOAuthApplicationSuccess({
            name: 'Test App',
            client_id: 'test-client',
            is_verified: true,
            logo_uri: null,
            required_scopes,
        })
    }

    it('ignores a no-access pick on a fully required object', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write', 'insight:read'])
        withRequiredScopes(['feature_flag:write'])
        logic.actions.setScopeAccess('feature_flag', 'none')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'feature_flag:write', 'insight:read'])
        const row = logic.values.scopeRows.find((r) => r.key === 'feature_flag')
        expect(row).toMatchObject({ minLevel: 'write', maxLevel: 'write', value: 'write' })
    })

    it('keeps a required write scope at write level under the list-wide read pick', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write', 'dashboard:write'])
        withRequiredScopes(['feature_flag:write'])
        setAllScopeAccess('read')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'dashboard:read', 'feature_flag:write'])
    })

    it('downgrades to read under the list-wide read pick when only the read level is required', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write'])
        withRequiredScopes(['feature_flag:read'])
        setAllScopeAccess('read')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'feature_flag:read'])
    })

    it('renders a locked row for required scopes the client did not request and grants them', () => {
        logic.actions.setScopes(['openid', 'insight:read'])
        withRequiredScopes(['feature_flag:read'])
        const row = logic.values.scopeRows.find((r) => r.key === 'feature_flag')
        expect(row).toMatchObject({ minLevel: 'read', maxLevel: 'read', value: 'read' })
        expect(logic.values.effectiveScopes).toEqual(
            expect.arrayContaining(['openid', 'insight:read', 'feature_flag:read'])
        )
        expect(logic.values.effectiveScopes).toHaveLength(3)
    })

    it('lists only what a step-up adds, and keeps what was granted before in the grant', () => {
        logic.actions.setScopes(['openid', 'insight:write', 'comment:write'])
        logic.actions.setEarlierGrant(['openid', 'insight:write'], { scoped_teams: [22], scoped_organizations: [] })
        logic.actions.setOauthAuthorizationValues({ access_type: 'teams', scoped_teams: [22] })
        setAllScopeAccess('none')

        expect(logic.values.scopeGroups.flatMap((group) => group.rows.map((row) => row.key))).toEqual(['comment'])

        expect(logic.values.scopeRows.find((r) => r.key === 'insight')).toMatchObject({
            minLevel: 'write',
            alreadyGranted: true,
            value: 'write',
        })
        expect(logic.values.scopeRows.find((r) => r.key === 'comment')).toMatchObject({ alreadyGranted: false })
        expect(logic.values.effectiveScopes).toEqual(['openid', 'insight:write'])

        logic.actions.setOauthAuthorizationValue('scoped_teams', [33])

        expect(logic.values.isStepUp).toBe(false)
        expect(logic.values.scopeGroups.flatMap((group) => group.rows.map((row) => row.key))).toEqual([
            'insight',
            'openid',
            'comment',
        ])
        expect(logic.values.effectiveScopes).toEqual(['openid'])
    })

    it.each([
        { requested: ['openid', 'insight:read'], expected: false },
        { requested: ['openid', 'insight:write'], expected: true },
        { requested: ['openid', 'insight:read', 'comment:read'], expected: true },
        { requested: ['openid', 'email', 'insight:read'], expected: true },
    ])('identifies additional access for $requested', ({ requested, expected }) => {
        logic.actions.setScopes(requested)
        logic.actions.setEarlierGrant(['openid', 'insight:read'], { scoped_teams: [22], scoped_organizations: [] })
        logic.actions.setOauthAuthorizationValues({ access_type: 'teams', scoped_teams: [22] })

        expect(logic.values.isStepUp).toBe(expected)
    })

    it('clamps an optional write above a required read floor to the floor, never below', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write'])
        withRequiredScopes(['feature_flag:read'])
        const row = logic.values.scopeRows.find((r) => r.key === 'feature_flag')
        expect(row).toMatchObject({ minLevel: 'read', maxLevel: 'write', value: 'write' })
        expect(logic.values.effectiveScopes).toContain('feature_flag:write')

        logic.actions.setScopeAccess('feature_flag', 'none')
        expect(logic.values.effectiveScopes).toEqual(['openid', 'feature_flag:read'])

        logic.actions.setScopeAccess('feature_flag', 'write')
        expect(logic.values.effectiveScopes).toContain('feature_flag:write')
    })

    it('renders the write level when a required write upgrades a requested read', () => {
        logic.actions.setScopes(['openid', 'feature_flag:read'])
        withRequiredScopes(['feature_flag:write'])
        const row = logic.values.scopeRows.find((r) => r.key === 'feature_flag')
        expect(row).toMatchObject({ minLevel: 'write', maxLevel: 'write', value: 'write' })
        expect(logic.values.effectiveScopes).toContain('feature_flag:write')
        expect(logic.values.effectiveScopes).toContain('feature_flag:read')
    })

    it('resets access selections when scopes are reloaded', () => {
        logic.actions.setScopes(['openid', 'feature_flag:write'])
        setAllScopeAccess('read')
        logic.actions.setScopeAccess('feature_flag', 'none')
        logic.actions.setScopes(['openid', 'insight:write'])
        expect(logic.values.effectiveScopes).toEqual(['openid', 'insight:write'])
    })

    it('loads an empty project list instead of failing for a user with no organization', async () => {
        useMocks({
            get: {
                '/api/projects/': () => [404, { detail: 'You need to belong to an organization.' }],
            },
        })
        userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, organization: null, organizations: [] })

        await expectLogic(logic, () => logic.actions.loadAllTeams())
            .toDispatchActions(['loadAllTeamsSuccess'])
            .toNotHaveDispatchedActions(['loadAllTeamsFailure'])
        expect(logic.values.allTeams).toEqual([])
    })

    it('creates an organization inline and selects its new project for a team-level grant', async () => {
        const newOrganization = { id: 'new-org', name: 'New org' }
        const newTeam = { id: 501, organization: newOrganization.id, name: 'Default project' }
        userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, organization: null, organizations: [], team: null })
        logic.actions.setRequiredAccessLevel('team')
        useMocks({
            get: {
                '/api/users/@me/': { ...MOCK_DEFAULT_USER, organizations: [newOrganization], team: newTeam },
                '/api/organizations/new-org/projects/': { results: [newTeam], next: null },
            },
            post: {
                '/api/organizations/': newOrganization,
            },
        })

        await expectLogic(logic, () => logic.actions.createNewOrganization('New org')).toFinishAllListeners()

        expect(logic.values.selectedOrganization).toBe(newOrganization.id)
        expect(logic.values.oauthAuthorization.scoped_teams).toEqual([newTeam.id])
        expect(logic.values.newOrganizationLoading).toBe(false)
    })

    it.each<{ failing: string; get: Record<string, MockSignature> }>([
        {
            failing: 'user',
            get: { '/api/users/@me/': () => [500, { detail: 'Server error' }] },
        },
        {
            failing: 'project',
            get: {
                '/api/users/@me/': { ...MOCK_DEFAULT_USER, organizations: [{ id: 'new-org', name: 'New org' }] },
                '/api/organizations/new-org/projects/': () => [500, { detail: 'Server error' }],
            },
        },
    ])('offers a reload instead of a retry when the $failing refresh fails after creation', async ({ get }) => {
        const toastError = jest.spyOn(lemonToast, 'error')
        userLogic.actions.loadUserSuccess({ ...MOCK_DEFAULT_USER, organization: null, organizations: [], team: null })
        useMocks({ get, post: { '/api/organizations/': { id: 'new-org', name: 'New org' } } })

        await expectLogic(logic, () => logic.actions.createNewOrganization('New org')).toFinishAllListeners()

        expect(toastError).toHaveBeenCalledWith(
            expect.stringContaining('Reload the page'),
            expect.objectContaining({ button: expect.objectContaining({ label: 'Reload' }) })
        )
        expect(userLogic.values.user).not.toBeNull()
        expect(logic.values.newOrganizationLoading).toBe(false)
        toastError.mockRestore()
    })

    const HINT_TEAMS = [
        { id: 11, organization: 'org-a', name: 'A project' },
        { id: 22, organization: 'org-b', name: 'B project' },
    ]
    const CURRENT_TEAM = {
        id: MOCK_DEFAULT_USER.team?.id,
        organization: MOCK_DEFAULT_USER.organization?.id,
        name: 'Current project',
    }

    // Once teams load, a team_id hint resolves to that project + its org; an
    // inaccessible hint falls back to the user's current org/team.
    const hintResolutionCases: {
        name: string
        hint: number
        teams: any[]
        expectedOrg: string | undefined
        expectedTeams: (number | undefined)[]
    }[] = [
        {
            name: 'resolves the hinted project and its org from the team_id param',
            hint: 22,
            teams: HINT_TEAMS,
            expectedOrg: 'org-b',
            expectedTeams: [22],
        },
        {
            name: 'falls back to the current org/team when the hinted team is inaccessible',
            hint: 999,
            teams: [...HINT_TEAMS, CURRENT_TEAM],
            expectedOrg: MOCK_DEFAULT_USER.organization?.id,
            expectedTeams: [MOCK_DEFAULT_USER.team?.id],
        },
    ]

    it.each(hintResolutionCases)('team_id hint $name', ({ hint, teams, expectedOrg, expectedTeams }) => {
        logic.actions.setTeamHint(hint)
        logic.actions.setRequiredAccessLevel('team')
        logic.actions.loadAllTeamsSuccess(teams as any)
        expect(logic.values.teamHint).toBeNull()
        expect(logic.values.selectedOrganization).toBe(expectedOrg)
        expect(logic.values.oauthAuthorization.scoped_teams).toEqual(expectedTeams)
    })

    it.each([
        {
            name: 'its projects',
            requiredAccessLevel: null,
            earlierAccess: { scoped_teams: [11], scoped_organizations: [] },
            expected: { access_type: 'teams', scoped_teams: [11] },
        },
        {
            name: 'its organizations',
            requiredAccessLevel: null,
            earlierAccess: { scoped_teams: [], scoped_organizations: ['org-b'] },
            expected: { access_type: 'organizations', scoped_organizations: ['org-b'] },
        },
        {
            name: 'its project when the app requires one',
            requiredAccessLevel: 'project',
            earlierAccess: { scoped_teams: [22], scoped_organizations: [] },
            expected: { access_type: 'teams', scoped_teams: [22] },
        },
        {
            name: 'its organization when the app requires one',
            requiredAccessLevel: 'organization',
            earlierAccess: { scoped_teams: [], scoped_organizations: ['org-b'] },
            expected: { access_type: 'organizations', scoped_organizations: ['org-b'] },
        },
    ])('a step-up pre-selects the earlier grant: $name', ({ requiredAccessLevel, earlierAccess, expected }) => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            oauth_scope_resolution: {
                scopes: ['comment:write', 'insight:write', 'openid'],
                was_defaulted: false,
                already_granted_scopes: ['insight:write', 'openid'],
                earlier_access: earlierAccess,
            },
        } as AppContext
        const params = new URLSearchParams({
            client_id: 'test-client',
            redirect_uri: 'https://example.com/callback',
            response_type: 'code',
            scope: 'comment:write',
            ...(requiredAccessLevel ? { required_access_level: requiredAccessLevel } : {}),
        })

        router.actions.push(`/oauth/authorize?${params.toString()}`)
        logic.actions.loadAllTeamsSuccess(HINT_TEAMS as any)

        expect(logic.values.oauthAuthorization).toMatchObject(expected)
        expect(logic.values.scopeRows.find((r) => r.key === 'insight')).toMatchObject({
            alreadyGranted: true,
            minLevel: 'write',
        })
    })

    // Before teams load, a pending hint suppresses the eager current-org selection
    // (so a fast CTA click can't authorize the wrong project), while the no-hint
    // path keeps pre-selecting the current org/team.
    const eagerSelectionCases: {
        name: string
        hint: number | null
        expectedOrg: string | null | undefined
        expectedTeams: (number | undefined)[]
    }[] = [
        {
            name: 'leaves the selection empty while a team_id hint is pending',
            hint: 22,
            expectedOrg: null,
            expectedTeams: [],
        },
        {
            name: 'pre-selects the current org/team when no team_id hint is given',
            hint: null,
            expectedOrg: MOCK_DEFAULT_USER.organization?.id,
            expectedTeams: [MOCK_DEFAULT_USER.team?.id],
        },
    ]

    it.each(eagerSelectionCases)('before teams load, $name', ({ hint, expectedOrg, expectedTeams }) => {
        if (hint !== null) {
            logic.actions.setTeamHint(hint)
        }
        logic.actions.setRequiredAccessLevel('team')
        expect(logic.values.selectedOrganization).toBe(expectedOrg)
        expect(logic.values.oauthAuthorization.scoped_teams).toEqual(expectedTeams)
    })

    it('pre-selects the current organization when the app requires organization access', () => {
        logic.actions.setRequiredAccessLevel('organization')
        expect(logic.values.oauthAuthorization).toMatchObject({
            access_type: 'organizations',
            scoped_organizations: [MOCK_DEFAULT_USER.organization?.id],
        })
    })

    // Opaque client-owned params must reach the API byte-for-byte, whatever they look like.
    it.each([
        { name: 'the server sets no flag', flag: undefined, expected: false },
        { name: 'the server sets the flag to false', flag: false, expected: false },
        { name: 'the server sets the flag to true', flag: true, expected: true },
    ])('reports access controls as $expected when $name', ({ flag, expected }) => {
        const original = window.POSTHOG_APP_CONTEXT
        window.POSTHOG_APP_CONTEXT = { ...original, oauth_consent_access_controls_apply: flag } as AppContext
        try {
            logic.unmount()
            logic = oauthAuthorizeLogic()
            logic.mount()
            expect(logic.values.accessControlsApply).toBe(expected)
        } finally {
            window.POSTHOG_APP_CONTEXT = original
        }
    })

    describe('when the app skips consent but the sign-in is too old', () => {
        beforeEach(() => {
            useMocks({ post: { '/api/login/precheck': () => [200, {}] } })
            // jsdom reports the page reload as not implemented
            jest.spyOn(console, 'error').mockImplementation(() => {})
            logic.unmount()
            window.POSTHOG_APP_CONTEXT = {
                ...window.POSTHOG_APP_CONTEXT,
                oauth_reauthentication_required: true,
                oauth_application: {
                    name: 'Example app',
                    client_id: 'example-client',
                    is_verified: true,
                    logo_uri: null,
                    required_scopes: [],
                },
            } as AppContext
            logic = oauthAuthorizeLogic()
            logic.mount()
            router.actions.push('/oauth/authorize', { client_id: 'example-client' })
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        it('opens the sign-in prompt for the app on load, and reloads the request once it succeeds', async () => {
            expect(timeSensitiveAuthenticationLogic.values.showAuthenticationModal).toBe(true)
            expect(timeSensitiveAuthenticationLogic.values.reauthenticationPrompt?.title).toBe(
                "Confirm it's you to connect Example app"
            )

            await expectLogic(logic).toNotHaveDispatchedActions(['loadAllTeams'])

            await expectLogic(logic, () => apiStatusLogic.actions.resolveSensitiveAction('success'))
                .toDispatchActions(['continueAfterReauthentication'])
                .toMatchValues({ isContinuingAfterReauthentication: true, reauthenticationDismissed: false })
        })

        it('offers the sign-in again after the person closes the prompt', async () => {
            await expectLogic(logic, () => timeSensitiveAuthenticationLogic.actions.setDismissedReauthentication(true))
                .toDispatchActions([logic.actionCreators.setReauthenticationDismissed(true)])
                .toMatchValues({ reauthenticationDismissed: true, isContinuingAfterReauthentication: false })

            logic.actions.reauthenticate()

            expect(timeSensitiveAuthenticationLogic.values.showAuthenticationModal).toBe(true)
            await expectLogic(logic).toMatchValues({ reauthenticationDismissed: false })
        })
    })

    describe('OAuth parameter passthrough', () => {
        const JSON_STATE = '{"flow_id":"5a8f3d48-c841-4375-b06d-5c828c86282d","provider":"posthog"}'

        let sentBody: Record<string, any>

        beforeEach(() => {
            sentBody = {}
            useMocks({
                post: {
                    '/oauth/authorize/': async ({ request }) => {
                        sentBody = (await request.json()) as Record<string, any>
                        // No `redirect_to`, so the logic does not navigate the test page away.
                        return {}
                    },
                },
            })
        })

        const authorizeWithSearch = async (search: string): Promise<Record<string, any>> => {
            // `replaceState` rather than `router.actions.push`: push rebuilds the search string
            // from kea-router's decoded values, so it cannot reproduce a raw inbound URL.
            window.history.replaceState({}, '', `/oauth/authorize${search}`)
            await logic.asyncActions.cancel().catch(() => undefined)
            return sentBody
        }

        it('sends a JSON state as the verbatim string the client provided', async () => {
            const search = `?client_id=abc&state=${encodeURIComponent(JSON_STATE)}`
            // This is what kea-router hands to `searchParams` — the value we must not send.
            expect(decodeParams(search, '?').state).toEqual({
                flow_id: '5a8f3d48-c841-4375-b06d-5c828c86282d',
                provider: 'posthog',
            })

            const body = await authorizeWithSearch(search)
            expect(body.state).toBe(JSON_STATE)
            expect(body.client_id).toBe('abc')
        })

        it.each([
            ['a boolean-like state', 'true'],
            ['a numeric state with a leading zero', '0123'],
            ['an array-like state', '[1,2]'],
        ])('sends %s unchanged', async (_name, state) => {
            const body = await authorizeWithSearch(`?state=${encodeURIComponent(state)}`)
            expect(body.state).toBe(state)
        })

        it('sends null for a parameter the client omitted', async () => {
            const body = await authorizeWithSearch('?client_id=abc')
            expect(body.state).toBeNull()
            expect(body.nonce).toBeNull()
        })

        it('grants only the EMA scope, for the first organization that qualifies', async () => {
            const original = window.POSTHOG_APP_CONTEXT
            window.POSTHOG_APP_CONTEXT = {
                ...original,
                oauth_scope_resolution: { scopes: ['ema_issuer:manage'], was_defaulted: false },
                oauth_ema_issuer_consent: {
                    scope: 'ema_issuer:manage',
                    organizations: [
                        { id: 'org-member', name: 'Member org', verified_domains: [], disabled_reason: 'Not admin' },
                        {
                            id: 'org-admin',
                            name: 'Admin org',
                            verified_domains: ['example.com'],
                            disabled_reason: null,
                        },
                    ],
                },
            } as AppContext
            try {
                router.actions.push('/oauth/authorize', { client_id: 'abc', scope: 'ema_issuer:manage' })

                await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

                expect(sentBody).toMatchObject({
                    scope: 'ema_issuer:manage',
                    access_level: 'organization',
                    scoped_organizations: ['org-admin'],
                    allow: true,
                })
            } finally {
                window.POSTHOG_APP_CONTEXT = original
            }
        })
    })

    describe('setup step for a new connector signup', () => {
        let grantRequests: Record<string, any>[]

        // No `redirect_to` in the response, so the logic does not navigate the test page away.
        const recordGrant: MockSignature = async ({ request }) => {
            grantRequests.push((await request.json()) as Record<string, any>)
            return [200, {}]
        }

        const mountWithSetupStep = (enabled: boolean | undefined): void => {
            logic.unmount()
            window.POSTHOG_APP_CONTEXT = {
                ...window.POSTHOG_APP_CONTEXT,
                oauth_connect_setup_step: enabled,
            } as AppContext
            logic = oauthAuthorizeLogic()
            logic.mount()
        }

        beforeEach(() => {
            grantRequests = []
            useMocks({ post: { '/oauth/authorize/': recordGrant } })
        })

        afterEach(() => {
            jest.useRealTimers()
            jest.restoreAllMocks()
        })

        it.each([
            { enabled: undefined, showsStep: false },
            { enabled: false, showsStep: false },
            { enabled: true, showsStep: true },
        ])('with the step set to $enabled, authorizing shows the step: $showsStep', async ({ enabled, showsStep }) => {
            mountWithSetupStep(enabled)

            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            expect(logic.values.setupStepVisible).toBe(showsStep)
            expect(grantRequests).toHaveLength(showsStep ? 0 : 1)
        })

        it('grants access once the person leaves the step', async () => {
            mountWithSetupStep(true)
            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            await expectLogic(logic, () => logic.actions.leaveSetupStep('github')).toFinishAllListeners()

            expect(grantRequests).toEqual([expect.objectContaining({ allow: true })])
        })

        it.each([
            { leftWith: null, exit: 'timeout' },
            { leftWith: 'github' as const, exit: 'github' },
        ])(
            'with the step open for five minutes after leaving with $leftWith, grants access once with exit $exit',
            async ({ leftWith, exit }) => {
                jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
                mountWithSetupStep(true)
                logic.actions.submitOauthAuthorization()
                await jest.advanceTimersByTimeAsync(0)
                expect(logic.values.setupStepVisible).toBe(true)
                if (leftWith) {
                    logic.actions.leaveSetupStep(leftWith)
                }

                await jest.advanceTimersByTimeAsync(SETUP_STEP_TIMEOUT_MS)
                jest.useRealTimers()
                await expectLogic(logic).toFinishAllListeners()

                expect(logic.values.setupStepExit).toBe(exit)
                expect(grantRequests).toHaveLength(1)
            }
        )

        it.each([
            { name: 'after the step', enabled: true, exit: 'github' as const, reported: true },
            { name: 'without the step', enabled: false, exit: null, reported: false },
        ])('reports leaving for the app $name: $reported', async ({ enabled, exit, reported }) => {
            const capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
            mountWithSetupStep(enabled)
            if (exit) {
                await expectLogic(logic, () => logic.actions.leaveSetupStep(exit)).toFinishAllListeners()
            }

            logic.actions.setRedirecting('https://example.com/callback?code=test-auth-code')

            expect(capture.mock.calls.filter(([event]) => event === 'oauth_setup_step_redirected')).toEqual(
                reported
                    ? [['oauth_setup_step_redirected', expect.objectContaining({ exit }), { transport: 'sendBeacon' }]]
                    : []
            )
        })

        it('returns to the consent form when the grant fails, and grants on the next authorize', async () => {
            jest.spyOn(lemonToast, 'error').mockImplementation(jest.fn())
            useMocks({ post: { '/oauth/authorize/': () => [400, { error: 'invalid_scope' }] } })
            mountWithSetupStep(true)
            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()

            await expectLogic(logic, () => logic.actions.leaveSetupStep('skip')).toFinishAllListeners()
            expect(logic.values.setupStepVisible).toBe(false)

            useMocks({ post: { '/oauth/authorize/': recordGrant } })
            await expectLogic(logic, () => logic.actions.submitOauthAuthorization()).toFinishAllListeners()
            expect(logic.values.setupStepVisible).toBe(false)
            expect(grantRequests).toHaveLength(1)
        })
    })

    describe('account selection', () => {
        const CONTINUE_PATH = '/oauth/authorize/?client_id=abc&state=%7B%22a%22%3A%22b%2Bc%22%7D&prompt=consent'

        beforeEach(() => {
            jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
            window.POSTHOG_APP_CONTEXT = {
                ...window.POSTHOG_APP_CONTEXT,
                oauth_account_selection: { continue_path: CONTINUE_PATH },
            } as AppContext
            router.actions.push('/')
            logic.unmount()
            logic = oauthAuthorizeLogic()
            logic.mount()
        })

        afterEach(() => {
            jest.restoreAllMocks()
        })

        it('shows the chooser without loading the consent screen data', async () => {
            await expectLogic(logic).clearHistory()
            await expectLogic(logic, () => {
                router.actions.push('/oauth/authorize', { client_id: 'abc', prompt: 'select_account' })
            })
                .toDispatchActions(['loadOAuthApplication'])
                .toNotHaveDispatchedActions(['loadAllTeams', 'setScopes'])
            expect(logic.values.accountSelection?.continue_path).toBe(CONTINUE_PATH)
        })

        it.each([
            ['loads the request without the chooser', 200, [CONTINUE_PATH]],
            ['stays when another tab switched accounts since the page loaded', 409, []],
        ])('continuing as the current account %s', async (_, meStatus, expectedReplacements) => {
            useMocks({ get: { '/api/users/@me/': () => [meStatus, MOCK_DEFAULT_USER] } })
            const originalLocation = window.location
            const replace = jest.fn()
            Object.defineProperty(window, 'location', {
                value: { ...originalLocation, replace, reload: jest.fn() },
                configurable: true,
            })
            try {
                await expectLogic(logic, () => logic.actions.chooseAccount('current_account')).toFinishAllListeners()
            } finally {
                Object.defineProperty(window, 'location', { value: originalLocation, configurable: true })
            }

            expect(replace.mock.calls.map(([url]) => url)).toEqual(expectedReplacements)
            expect(posthog.capture).toHaveBeenCalledWith(
                'oauth_account_selection_chosen',
                expect.objectContaining({
                    choice: 'current_account',
                    $current_url: originalLocation.origin + originalLocation.pathname,
                }),
                { send_instantly: true }
            )
        })

        it('signs out through the logout form, which returns to the request without the chooser', () => {
            // The real logout listener submits a <form>, which jsdom doesn't implement
            const submit = jest.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(() => undefined)

            logic.actions.chooseAccount('different_account')

            const submitted = submit.mock.contexts[0] as HTMLFormElement | undefined
            expect(submitted?.getAttribute('action')).toBe('/logout')
            expect(submitted?.getAttribute('method')).toBe('POST')
            expect((submitted?.elements.namedItem('next') as HTMLInputElement | null)?.value).toBe(CONTINUE_PATH)
            expect(posthog.capture).toHaveBeenCalledWith(
                'oauth_account_selection_chosen',
                expect.objectContaining({ choice: 'different_account' }),
                { send_instantly: true }
            )
        })

        it.each([
            [
                'another signed-in account switches to it and loads the request',
                'signed_in_account' as const,
                CONTINUE_PATH,
            ],
            [
                'a different account sets this one aside and opens the login form for the request',
                'different_account' as const,
                `/login?next=${encodeURIComponent(CONTINUE_PATH)}&add_account=true`,
            ],
        ])('choosing %s', async (_, choice, expectedUrl) => {
            const parked = {
                id: 'parked',
                email: 'other@example.com',
                first_name: '',
                last_name: '',
                is_current: false,
                requires_sign_in: false,
            }
            useMocks({
                get: {
                    '/api/login/accounts/': () => [
                        200,
                        {
                            accounts: [
                                { ...parked, id: 'current', email: 'current@example.com', is_current: true },
                                parked,
                            ],
                            max_accounts: 3,
                        },
                    ],
                },
                post: { '/api/login/accounts/switch/': () => [204], '/api/login/accounts/add/': () => [204] },
            })
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.ACCOUNT_SWITCHING], {
                [FEATURE_FLAGS.ACCOUNT_SWITCHING]: true,
            })
            const originalLocation = window.location
            const replace = jest.fn()
            Object.defineProperty(window, 'location', { value: { ...originalLocation, replace }, configurable: true })

            try {
                await expectLogic(signedInAccountsLogic, () => {
                    router.actions.push('/oauth/authorize', { client_id: 'abc', prompt: 'select_account' })
                    signedInAccountsLogic.actions.loadSignedInAccounts()
                }).toDispatchActions(['loadSignedInAccountsSuccess'])
                expect(logic.values.chooserAccounts.map((account) => account.id)).toEqual(['current', 'parked'])

                await expectLogic(signedInAccountsLogic, () => {
                    logic.actions.chooseAccount(choice, parked)
                }).toFinishAllListeners()

                expect(replace).toHaveBeenCalledWith(expectedUrl)
            } finally {
                Object.defineProperty(window, 'location', { value: originalLocation, configurable: true })
            }
        })
    })

    describe('describeOAuthError', () => {
        it('names the parameter that the serializer rejected', () => {
            expect(describeOAuthError({ state: ['Not a valid string.'] })).toBe(
                'The application sent an incorrect authorization request. ' +
                    'The parameter "state" is not correct: Not a valid string.'
            )
        })

        it('describes every rejected parameter', () => {
            expect(describeOAuthError({ state: ['Not a valid string.'], scope: ['Unknown scope.'] })).toBe(
                'The application sent an incorrect authorization request. ' +
                    'The parameter "state" is not correct: Not a valid string. ' +
                    'The parameter "scope" is not correct: Unknown scope.'
            )
        })

        it('uses a non-field error as its own sentence', () => {
            expect(describeOAuthError({ non_field_errors: ['The request expired.'] })).toBe(
                'The application sent an incorrect authorization request. The request expired.'
            )
        })

        // `/oauth/authorize/` also fails with the RFC 6749 envelope (views.py:1274). Its keys
        // are not parameter names, and `ApiError.message` would show the code, not the prose.
        it('prefers the description over the code in an OAuth error envelope', () => {
            expect(
                describeOAuthError({
                    error: 'access_denied',
                    error_description: 'This organization has disabled AI data processing.',
                })
            ).toBe('This organization has disabled AI data processing.')
        })

        it.each([
            ['no body', undefined],
            ['a null body', null],
            ['a plain string body', 'Bad Request'],
            ['an array body', ['Bad Request']],
            ['a body without messages', { state: [] }],
            // Would otherwise read as a parameter named "error".
            ['an envelope with no description', { error: 'invalid_client' }],
            // DRF always sends a list, so a bare string is not a field error.
            ['a non-list field value', { state: 'Not a valid string.' }],
        ])('returns null for %s, so the caller falls back', (_name, data) => {
            expect(describeOAuthError(data)).toBeNull()
        })
    })
    describe('grouping', () => {
        it('puts every row in its product-area group, required and identity rows included', () => {
            logic.actions.setScopes(['openid', 'feature_flag:write', 'session_recording:write', 'insight:write'])
            withRequiredScopes(['feature_flag:write', 'experiment:read'])

            const groups = logic.values.scopeGroups

            expect(groups.map((group) => [group.label, group.rows.map((row) => row.key)])).toEqual([
                ['Product analytics', ['insight']],
                ['Session replay', ['session_recording']],
                ['Feature flags, experiments & surveys', ['experiment', 'feature_flag']],
                ['Organization & account', ['openid']],
            ])
            expect(groups[3].rows[0]).toMatchObject({ value: 'read', minLevel: 'read', maxLevel: 'read' })
            expect(scopeGroupsStartOpen(groups)).toBe(true)
        })

        it('starts closed past the open threshold', () => {
            logic.actions.setScopes(
                ['insight', 'dashboard', 'query', 'cohort', 'action', 'person', 'survey', 'experiment', 'notebook'].map(
                    (object) => `${object}:read`
                )
            )
            expect(scopeGroupsStartOpen(logic.values.scopeGroups)).toBe(false)
        })

        it('gives the wildcard a group of its own', () => {
            logic.actions.setScopes(['openid', '*'])
            expect(logic.values.scopeGroups.map((group) => [group.label, group.rows.map((row) => row.key)])).toEqual([
                ['Full access', ['*']],
                ['Organization & account', ['openid']],
            ])
        })

        it('sets every row of a group with one group action, clamped to each ceiling', () => {
            logic.actions.loadOAuthApplicationSuccess({
                name: 'Test app',
                client_id: 'test-client',
                is_verified: true,
                logo_uri: null,
            })
            logic.actions.setScopes(['openid', 'session_recording:write', 'session_recording_playlist:read'])
            logic.actions.setScopeGroupAccess(['session_recording', 'session_recording_playlist'], 'none')
            expect(logic.values.effectiveScopes).toEqual(['openid'])
            expect(scopeGroupLevel(logic.values.scopeRows)).toBe('none')
            expect(scopeGroupTooltip(logic.values.scopeRows, 'none')).toBeUndefined()
            const [recordingRow, playlistRow] = logic.values.scopeRows
            const requiredRows = [
                {
                    ...recordingRow,
                    minLevel: 'read' as const,
                    value: 'read' as const,
                    disabledReasons: { none: 'Test app requires at least read access' },
                },
                playlistRow,
            ]
            expect(scopeGroupLevel(requiredRows)).toBe('none')
            expect(scopeGroupTooltip(requiredRows, 'none')).toBe(
                '1 of these permissions stays at read: Test app requires at least read access.'
            )
            logic.actions.setScopeGroupAccess(['session_recording', 'session_recording_playlist'], 'write')
            expect(logic.values.effectiveScopes).toEqual([
                'openid',
                'session_recording:write',
                'session_recording_playlist:read',
            ])
            expect(scopeGroupLevel(logic.values.scopeRows)).toBe('write')
            expect(scopeGroupTooltip(logic.values.scopeRows, 'write')).toBe(
                '1 of these permissions stays at read: Not requested by Test app.'
            )
            logic.actions.setScopeAccess('session_recording', 'read')
            expect(scopeGroupLevel(logic.values.scopeRows)).toBe('read')
            logic.actions.setScopeAccess('session_recording_playlist', 'none')
            expect(scopeGroupLevel(logic.values.scopeRows)).toBeUndefined()
        })
    })
})
