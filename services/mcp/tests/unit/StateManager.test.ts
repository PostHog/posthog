import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ApiClient } from '@/api/client'
import { MemoryCache } from '@/lib/cache/MemoryCache'
import { StateLookupCache } from '@/lib/cache/StateLookupCache'
import {
    ErrorCode,
    findPostHogPermissionError,
    formatPermissionErrorMessage,
    PostHogApiError,
    PostHogPermissionError,
    PostHogTransportError,
} from '@/lib/errors'
import { getPostHogClient } from '@/lib/posthog'
import { StateManager } from '@/lib/StateManager'
import type { ApiRedactedPersonalApiKey, ApiUser } from '@/schema/api'
import type {
    BusinessKnowledgeContent,
    CredentialDefaultsState,
    PinnedActiveContext,
    SessionScopedState,
    State,
} from '@/tools/types'

describe('StateManager', () => {
    let stateManager: StateManager
    let cache: MemoryCache<State>
    const mockUser: ApiUser = {
        distinct_id: 'distinct-123',
        email: 'test@example.com',
        organizations: [
            { id: 'org-1', name: 'Org 1' },
            { id: 'org-2', name: 'Org 2' },
        ],
        team: { id: 456, name: 'My Project', timezone: 'UTC', organization: 'org-1' },
        organization: { id: 'org-1', name: 'Org 1' },
    }

    const mockApiKey: ApiRedactedPersonalApiKey = {
        scopes: ['user:read', 'insight:write'],
        scoped_organizations: [],
        scoped_teams: [],
    }

    beforeEach(async () => {
        cache = new MemoryCache('test-user')
        await cache.clear()
        stateManager = new StateManager(cache, {} as ApiClient)
    })

    afterEach(() => {
        vi.restoreAllMocks()
    })

    it.each([
        {
            lookup: 'organization',
            context: { pin: { projectId: '456' }, projectId: '456' },
            resolve: (manager: StateManager) => manager.getOrgID(),
            expected: 'org-1',
        },
        {
            lookup: 'project',
            context: { pin: { organizationId: 'org-1' }, orgId: 'org-1' },
            resolve: (manager: StateManager) => manager.getProjectId(),
            expected: '456',
        },
        {
            lookup: 'default',
            context: { pin: {} },
            resolve: (manager: StateManager) => manager.setDefaultOrganizationAndProject(),
            expected: { organizationId: 'org-1', projectId: 456 },
        },
        {
            lookup: 'initialization',
            context: { pin: {} },
            resolve: (manager: StateManager) => manager.setDefaultOrganizationAndProject(),
            expected: { organizationId: 'org-2', projectId: 789 },
        },
    ])(
        'preserves a newer selection when an older $lookup lookup finishes',
        async ({ lookup, context, resolve, expected }) => {
            const sessionCache = new MemoryCache<SessionScopedState>(`stale-${lookup}`)
            await sessionCache.clear()
            await cache.setMany({
                apiKey: lookup === 'project' ? { ...mockApiKey, scoped_teams: [456] } : mockApiKey,
                apiKeyFetchedAt: Date.now(),
            })
            let finishLookup!: () => void
            let lookupRequested!: () => void
            const requested = new Promise<void>((resolve) => {
                lookupRequested = resolve
            })
            const gate = new Promise<void>((resolve) => {
                finishLookup = resolve
            })
            const api = {
                config: { apiToken: 'phx_test' },
                users: () => ({
                    me: async () => {
                        if (lookup === 'default' || lookup === 'initialization') {
                            lookupRequested()
                            await gate
                        }
                        return { success: true, data: mockUser }
                    },
                }),
                projects: () => ({
                    get: async () => {
                        lookupRequested()
                        await gate
                        return { success: true, data: { id: 456, organization: 'org-1' } }
                    },
                }),
            } as unknown as ApiClient
            const snapshot = (): PinnedActiveContext => ({
                ...context,
                sessionScoped: true,
            })
            const older = new StateManager(cache, api, snapshot(), sessionCache)
            const currentApi = {
                ...api,
                users: () => ({
                    me: async () => ({
                        success: true,
                        data: {
                            ...mockUser,
                            organization: { id: 'org-2', name: 'Other organization' },
                            team: { id: 789, name: 'Other project', organization: 'org-2' },
                        },
                    }),
                }),
            } as unknown as ApiClient
            const newer = new StateManager(cache, currentApi, snapshot(), sessionCache)
            const pending = resolve(older)
            await requested
            try {
                if (lookup === 'initialization') {
                    await newer.setDefaultOrganizationAndProject()
                } else {
                    await newer.setActiveContext({ orgId: 'org-2', projectId: '789' })
                }
            } finally {
                finishLookup()
            }

            const resolved = await pending
            const defaults = await sessionCache.get('defaultContext')
            expect({
                resolved,
                orgId: (await sessionCache.get('activeOrgId')) ?? defaults?.organizationId,
                projectId: (await sessionCache.get('activeProjectId')) ?? defaults?.projectId?.toString(),
            }).toEqual({
                resolved: expected,
                orgId: 'org-2',
                projectId: '789',
            })
        }
    )

    it.each([true, false, undefined])('reports lookup errors with cached suppression=%s', async (suppressed) => {
        const capture = vi.spyOn(getPostHogClient(), 'captureException').mockImplementation(() => {})
        const error = new Error('Synthetic project lookup failure')
        const lookup = vi
            .spyOn(stateManager, 'getApiKey')
            .mockRejectedValue(new Error('Synthetic introspection failure'))
        if (suppressed === undefined) {
            vi.spyOn(cache, 'get').mockRejectedValue(new Error('Synthetic cache failure'))
        } else {
            await cache.set('apiKey', { ...mockApiKey, suppress_analytics: suppressed })
        }

        await (stateManager as any)._reportException(error, 'default_org_project_projects_list_failed')

        expect(capture).toHaveBeenCalledWith(error, {
            properties: expect.objectContaining({ suppress_analytics: suppressed === true }),
        })
        expect(lookup).not.toHaveBeenCalled()
        capture.mockRestore()
    })

    describe('getUser', () => {
        it.each(['user', 'credential'] as const)(
            'shares a failed %s lookup and permits a later retry',
            async (kind) => {
                const load = vi
                    .fn()
                    .mockRejectedValueOnce(new Error('Synthetic lookup failure'))
                    .mockResolvedValue({ success: true, data: kind === 'user' ? mockUser : mockApiKey })
                const api = {
                    config: { apiToken: 'phx_test' },
                    users: () => ({ me: load }),
                    apiKeys: () => ({ current: load }),
                } as unknown as ApiClient
                const lookups = new StateLookupCache()
                const first = new StateManager(cache, api, undefined, undefined, lookups)
                const second = new StateManager(cache, api, undefined, undefined, lookups)
                const get = (manager: StateManager): Promise<unknown> =>
                    kind === 'user' ? manager.getUser() : manager.getApiKey()
                const failed = await Promise.allSettled([get(first), get(second)])
                expect(failed.map(({ status }) => status)).toEqual(['rejected', 'rejected'])
                expect(load).toHaveBeenCalledTimes(1)
                expect(await get(second)).toMatchObject(kind === 'user' ? mockUser : mockApiKey)
                expect(load).toHaveBeenCalledTimes(2)
            }
        )

        it('keeps shared lookup results bound to their credential cache scope', async () => {
            const lookups = new StateLookupCache()
            const managers = ['first-credential', 'second-credential'].map((scope) => {
                const scopedCache = new MemoryCache<State>(scope)
                const api = {
                    users: () => ({ me: async () => ({ success: true, data: { ...mockUser, distinct_id: scope } }) }),
                } as unknown as ApiClient
                return new StateManager(scopedCache, api, undefined, undefined, lookups)
            })
            expect(
                (await Promise.all(managers.map((manager) => manager.getUser()))).map((user) => user.distinct_id)
            ).toEqual(['first-credential', 'second-credential'])
        })

        it('should fetch and cache user on first call', async () => {
            const fetchUserSpy = vi.spyOn(stateManager as any, '_fetchUser').mockResolvedValue(mockUser)

            const result = await stateManager.getUser()

            expect(result).toEqual(mockUser)
            expect(fetchUserSpy).toHaveBeenCalledOnce()
        })

        it('should return cached user on subsequent calls', async () => {
            const fetchUserSpy = vi.spyOn(stateManager as any, '_fetchUser').mockResolvedValue(mockUser)

            await stateManager.getUser()
            const result = await stateManager.getUser()

            expect(result).toEqual(mockUser)
            expect(fetchUserSpy).toHaveBeenCalledOnce()
        })

        it('should throw error when user fetch fails', async () => {
            const error = new Error('API error')
            vi.spyOn(stateManager as any, '_fetchUser').mockRejectedValue(error)

            await expect(stateManager.getUser()).rejects.toThrow('API error')
        })
    })

    describe('getDistinctId', () => {
        it('should get distinct ID from cache if available', async () => {
            await cache.set('distinctId', 'cached-distinct-id')

            const result = await stateManager.getDistinctId()

            expect(result).toBe('cached-distinct-id')
        })

        it.each([
            {
                source: 'the key owner',
                apiKey: { ...mockApiKey, user_distinct_id: 'owner-1' },
                expected: 'owner-1',
                userCalls: 0,
            },
            { source: '/users/@me on an older backend', apiKey: mockApiKey, expected: 'distinct-123', userCalls: 1 },
        ])('resolves and caches the distinct ID from $source', async ({ apiKey, expected, userCalls }) => {
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(apiKey)
            const getUserSpy = vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.getDistinctId()

            expect(result).toBe(expected)
            expect(await cache.get('distinctId')).toBe(expected)
            expect(getUserSpy).toHaveBeenCalledTimes(userCalls)
        })

        it('refetches a cached key that predates the owner fields when /users/@me is refused', async () => {
            const current = vi.fn(async () => ({
                success: true,
                data: { ...mockApiKey, scopes: ['insight:read'], user_distinct_id: 'owner-1', current_team_id: 7 },
            }))
            const manager = new StateManager(cache, {
                config: { apiToken: 'phx_test' },
                apiKeys: () => ({ current }),
            } as unknown as ApiClient)
            await cache.setMany({ apiKey: { ...mockApiKey, scopes: ['insight:read'] }, apiKeyFetchedAt: Date.now() })
            vi.spyOn(manager, 'getUser').mockRejectedValue(new Error("Missing PostHog API scope: 'user:read'"))

            expect(await manager.getDistinctId()).toBe('owner-1')
            expect((await cache.get('apiKey'))?.current_team_id).toBe(7)
        })

        it('picks the default project from a fresh key response, not the cached one, when /users/@me is refused', async () => {
            const owner = { user_distinct_id: 'owner-1', current_organization_id: 'org-1' }
            const current = vi.fn(async () => ({
                success: true,
                data: { ...mockApiKey, scopes: ['insight:read'], ...owner, current_team_id: 8 },
            }))
            const manager = new StateManager(cache, {
                config: { apiToken: 'phx_test' },
                apiKeys: () => ({ current }),
            } as unknown as ApiClient)
            await cache.setMany({
                apiKey: { ...mockApiKey, scopes: ['insight:read'], ...owner, current_team_id: 7 },
                apiKeyFetchedAt: Date.now(),
            })
            vi.spyOn(manager, 'getUser').mockRejectedValue(new Error("Missing PostHog API scope: 'user:read'"))

            expect(await manager.setDefaultOrganizationAndProject()).toEqual({ organizationId: 'org-1', projectId: 8 })
        })
    })

    describe('getApiKey', () => {
        const cacheOnlyApi = { config: { apiToken: 'phx_test' } } as unknown as ApiClient
        const cacheOnlyOauthApi = { config: { apiToken: 'pha_test' } } as unknown as ApiClient

        function oauthApi(
            clientName: string | null,
            impersonated?: boolean,
            scope = 'insight:read',
            supportsStepUp?: boolean
        ): ApiClient {
            return {
                config: { apiToken: 'pha_test' },
                apiKeys: () => ({
                    current: async () => ({ success: false, error: { message: 'not a personal key' } }),
                }),
                oauth: () => ({
                    introspect: async () => ({
                        success: true,
                        data: {
                            active: true,
                            scope,
                            client_name: clientName,
                            is_impersonated: impersonated,
                            supports_step_up: supportsStepUp,
                        },
                    }),
                }),
            } as unknown as ApiClient
        }

        it.each([
            { impersonated: true, scope: 'insight:read', suppressed: false },
            { impersonated: false, scope: 'insight:read', suppressed: false },
            { impersonated: undefined, scope: 'insight:read', suppressed: false },
            { impersonated: false, scope: 'insight:read scout_experiment_internal:read', suppressed: true },
        ])(
            'caches impersonation=$impersonated and capture suppression=$suppressed from token scope',
            async ({ impersonated, scope, suppressed }) => {
                stateManager = new StateManager(cache, oauthApi(null, impersonated, scope))

                const result = await stateManager.getApiKey()

                expect(result.is_impersonated).toBe(impersonated === true)
                expect(result.suppress_analytics).toBe(suppressed)
                expect(await new StateManager(cache, cacheOnlyOauthApi).getApiKey()).toEqual(result)

                const otherTokenCache = new MemoryCache<State>('other-token')
                await otherTokenCache.clear()
                const otherToken = new StateManager(otherTokenCache, oauthApi(null, false))
                expect((await otherToken.getApiKey()).is_impersonated).toBe(false)
                expect((await otherToken.getApiKey()).suppress_analytics).toBe(false)
                expect((await stateManager.getApiKey()).is_impersonated).toBe(impersonated === true)
                expect((await stateManager.getApiKey()).suppress_analytics).toBe(suppressed)
            }
        )

        it.each([true, false, undefined])('reads supports_step_up=%s from introspection', async (supportsStepUp) => {
            stateManager = new StateManager(cache, oauthApi(null, false, 'insight:read', supportsStepUp))

            const result = await stateManager.getApiKey()

            expect(result.supports_step_up === true).toBe(supportsStepUp === true)
        })

        it.each([{ scopes: [] }, { scopes: ['scout_experiment_internal:read'] }])(
            'does not suppress personal-key telemetry for scopes $scopes',
            async ({ scopes }) => {
                const apiKey = { ...mockApiKey, scopes, suppress_analytics: true }
                const api = {
                    config: { apiToken: 'phx_test' },
                    apiKeys: () => ({ current: async () => ({ success: true, data: apiKey }) }),
                } as unknown as ApiClient

                const result = await new StateManager(cache, api).getApiKey()

                expect(result).toEqual({ ...apiKey, is_impersonated: false, suppress_analytics: false })
                expect(await new StateManager(cache, cacheOnlyApi).getApiKey()).toEqual(result)
            }
        )

        it.each([
            { apiToken: 'phx_test', expectedScopes: ['user:read', 'cdp:read'] },
            { apiToken: 'unrecognized-token', expectedScopes: ['user:read', 'cdp:read'] },
            { apiToken: 'pha_test', expectedScopes: mockApiKey.scopes },
        ])(
            're-reads expired scopes only for a token that keeps its value ($apiToken)',
            async ({ apiToken, expectedScopes }) => {
                vi.useFakeTimers()
                try {
                    const current = vi
                        .fn()
                        .mockResolvedValueOnce({ success: true, data: mockApiKey })
                        .mockResolvedValue({
                            success: true,
                            data: { ...mockApiKey, scopes: ['user:read', 'cdp:read'] },
                        })
                    const api = { config: { apiToken }, apiKeys: () => ({ current }) } as unknown as ApiClient
                    const manager = new StateManager(cache, api)

                    expect((await manager.getApiKey()).scopes).toEqual(mockApiKey.scopes)

                    vi.advanceTimersByTime(60 * 1000)
                    expect((await manager.getApiKey()).scopes).toEqual(mockApiKey.scopes)

                    vi.advanceTimersByTime(2 * 60 * 1000)
                    expect((await manager.getApiKey()).scopes).toEqual(expectedScopes)
                } finally {
                    vi.useRealTimers()
                }
            }
        )

        it.each([
            { label: 'an outage', error: new Error('API unreachable'), reported: true },
            { label: 'a rejected key', error: new Error(ErrorCode.INVALID_API_KEY), reported: false },
            { label: 'an inactive token', error: new Error(ErrorCode.INACTIVE_OAUTH_TOKEN), reported: false },
        ])('keeps the cached scopes when a refresh fails from $label', async ({ error, reported }) => {
            vi.useFakeTimers()
            try {
                const current = vi
                    .fn()
                    .mockResolvedValueOnce({ success: true, data: mockApiKey })
                    .mockRejectedValue(error)
                const api = { config: { apiToken: 'phx_test' }, apiKeys: () => ({ current }) } as unknown as ApiClient

                await new StateManager(cache, api).getApiKey()
                vi.advanceTimersByTime(3 * 60 * 1000)

                const stateManager = new StateManager(cache, api)
                const reportSpy = vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})

                expect((await stateManager.getApiKey()).scopes).toEqual(mockApiKey.scopes)
                expect(reportSpy).toHaveBeenCalledTimes(reported ? 1 : 0)
            } finally {
                vi.useRealTimers()
            }
        })

        it.each([
            { label: 'a 401', error: new Error('INVALID_API_KEY: token revoked'), rejected: true },
            {
                label: 'a 403 for an unknown token',
                error: new PostHogApiError({
                    status: 403,
                    statusText: 'Forbidden',
                    body: '',
                    url: 'https://us.posthog.com/oauth/introspect',
                    method: 'POST',
                }),
                rejected: true,
            },
            {
                label: 'a 503',
                error: new PostHogApiError({
                    status: 503,
                    statusText: 'Service Unavailable',
                    body: '',
                    url: 'https://us.posthog.com/oauth/introspect',
                    method: 'POST',
                }),
                rejected: false,
            },
            { label: 'an outage', error: new Error('Network error: fetch failed'), rejected: false },
        ])(
            'reports an introspection failure from $label as a rejection only when the token is refused',
            async ({ error: introspectError, rejected }) => {
                const api = {
                    config: { apiToken: 'pha_test' },
                    apiKeys: () => ({
                        current: async () => ({ success: false, error: { message: 'not a personal key' } }),
                    }),
                    oauth: () => ({ introspect: async () => ({ success: false, error: introspectError }) }),
                } as unknown as ApiClient

                const error = await new StateManager(cache, api).getApiKey().catch((e: Error) => e)

                expect(error).toBeInstanceOf(Error)
                expect((error as Error).message.includes('INVALID_API_KEY')).toBe(rejected)
            }
        )

        it.each([
            { label: 'an OAuth app name', clientName: 'Claude', expected: 'Claude' },
            { label: 'no OAuth app name', clientName: null, expected: undefined },
        ])('stamps $label onto the live client so the same request forwards it', async ({ clientName, expected }) => {
            const api = oauthApi(clientName)
            const secondApi = oauthApi(clientName)
            const lookups = new StateLookupCache()
            stateManager = new StateManager(cache, api, undefined, undefined, lookups)
            const second = new StateManager(cache, secondApi, undefined, undefined, lookups)

            await Promise.all([stateManager.getApiKey(), second.getApiKey()])

            expect(api.config.oauthClientName).toBe(expected)
            expect(secondApi.config.oauthClientName).toBe(expected)
            expect(await cache.get('clientName')).toBe(expected)
        })

        describe('with a project secret API key', () => {
            const pinned: PinnedActiveContext = { pin: { projectId: '42' }, sessionScoped: false, projectId: '42' }

            function secretKeyApi(request: ApiClient['request']): ApiClient {
                return { config: { apiToken: 'phs_test' }, request } as unknown as ApiClient
            }

            it('resolves the session from one read of what the key can access', async () => {
                const request = vi.fn(async () => ({ results: [] }))
                const manager = new StateManager(cache, secretKeyApi(request as ApiClient['request']), pinned)

                const apiKey = await manager.getApiKey()

                expect(request).toHaveBeenCalledWith({
                    method: 'GET',
                    path: '/api/projects/@current/business_knowledge/access/',
                })
                expect(apiKey.scopes).toEqual(['business_knowledge:read'])
                expect(apiKey.scoped_teams).toEqual([42])
                expect(apiKey.mcp_allowed_tools).toContain('business-knowledge-documents-search')
                expect(await manager.getDistinctId()).toMatch(/^psak-42-/)
                expect(await manager.getAnalyticsContext()).toEqual({ projectId: '42' })
                expect(await manager.getAiConsentGiven()).toBeUndefined()
            })

            it('checks the key again when the same key arrives with another project', async () => {
                const request = vi.fn(async () => ({ results: [] }))
                const api = secretKeyApi(request as ApiClient['request'])
                await new StateManager(cache, api, pinned).getApiKey()

                const other: PinnedActiveContext = { pin: { projectId: '7' }, sessionScoped: false, projectId: '7' }
                const apiKey = await new StateManager(cache, api, other).getApiKey()

                expect(apiKey.scoped_teams).toEqual([7])
                expect(apiKey.user_distinct_id).toMatch(/^psak-7-/)
            })

            it.each([
                ['an unknown key', new Error(ErrorCode.INVALID_API_KEY), ErrorCode.INVALID_API_KEY],
                [
                    'a key without the scope',
                    new PostHogPermissionError({
                        detail: "API key missing required scope 'business_knowledge:read'",
                        missingScope: 'business_knowledge:read',
                        url: 'http://localhost/api/projects/42/business_knowledge/libraries/',
                        method: 'GET',
                    }),
                    'Connect your agent',
                ],
                [
                    'a project ID that does not exist',
                    new PostHogApiError({
                        status: 404,
                        statusText: 'Not Found',
                        body: '{"detail":"Project not found."}',
                        url: 'http://localhost/api/projects/42/business_knowledge/libraries/',
                        method: 'GET',
                    }),
                    'Connect your agent',
                ],
            ])('rejects %s with a message for that case', async (_, failure, expected) => {
                const request = vi.fn(async () => {
                    throw failure
                })
                const manager = new StateManager(cache, secretKeyApi(request as ApiClient['request']), pinned)

                const error = await manager.getApiKey().catch((e: Error) => e)

                const permissionError = findPostHogPermissionError(error)
                const text = permissionError ? formatPermissionErrorMessage(permissionError) : (error as Error).message
                expect(text).toContain(expected)
            })
        })
    })

    describe('setDefaultOrganizationAndProject', () => {
        it('should handle team-scoped API key with single team', async () => {
            const teamScopedApiKey = {
                ...mockApiKey,
                scoped_teams: [456],
            }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(teamScopedApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.projectId).toBe(456)
            expect(result.organizationId).toBeUndefined()
        })

        it('should prefer the active team when it is in a multi-team scoped list', async () => {
            const multiTeamApiKey = {
                ...mockApiKey,
                scoped_teams: [123, 456, 789],
            }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(multiTeamApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.projectId).toBe(456)
            expect(result.organizationId).toBeUndefined()
            expect(await cache.get('projectId')).toBe('456')
        })

        it('should fall back to the first scoped team when the active team is not in the list', async () => {
            const multiTeamApiKey = {
                ...mockApiKey,
                scoped_teams: [123, 789],
            }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(multiTeamApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.projectId).toBe(123)
            expect(result.organizationId).toBeUndefined()
            expect(await cache.get('projectId')).toBe('123')
        })

        it("should use user's active org and team when no scoped restrictions", async () => {
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(mockApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-1')
            expect(result.projectId).toBe(456)
            expect(await cache.get('orgId')).toBe('org-1')
            expect(await cache.get('projectId')).toBe('456')
        })

        const notFound = new PostHogApiError({
            status: 404,
            statusText: 'Not Found',
            body: '',
            url: 'https://us.posthog.com/api/projects/456/',
            method: 'GET',
        })
        const readableKey = { ...mockApiKey, scopes: ['user:read', 'project:read'], user_distinct_id: 'distinct-123' }

        const managersSharingCredentialStores = (
            label: string,
            api: (token: string) => ApiClient
        ): ((token: string, apiKey?: ApiRedactedPersonalApiKey) => Promise<StateManager>) => {
            const credentialCaches = new Map<string, MemoryCache<CredentialDefaultsState>>()
            const credentialCacheFor = (ownerKey: string): MemoryCache<CredentialDefaultsState> => {
                const existing = credentialCaches.get(ownerKey)
                if (existing) {
                    return existing
                }
                const created = new MemoryCache<CredentialDefaultsState>(`credential-${label}-${credentialCaches.size}`)
                credentialCaches.set(ownerKey, created)
                return created
            }
            return async (token, apiKey = readableKey) => {
                const tokenCache = new MemoryCache<State>(`${token}-${label}`)
                await tokenCache.clear()
                await tokenCache.setMany({ apiKey, oauthClientId: 'client-1' })
                return new StateManager(
                    tokenCache,
                    api(token),
                    undefined,
                    undefined,
                    new StateLookupCache(),
                    credentialCacheFor
                )
            }
        }

        it.each([
            {
                change: 'the frozen project is still readable',
                lookup: { success: true, data: { id: 456 } },
                expected: '456',
            },
            { change: 'the frozen project is deleted', lookup: { success: false, error: notFound }, expected: '999' },
            {
                change: 'the owner lost access to the frozen project',
                lookup: {
                    success: false,
                    error: new PostHogPermissionError({
                        detail: 'You do not have access to this project.',
                        url: '/api/projects/456/',
                        method: 'GET',
                    }),
                },
                expected: '999',
            },
            {
                change: 'the credential lacks project:read',
                apiKey: { ...readableKey, scopes: ['user:read'] },
                lookup: { success: true, data: { id: 456 } },
                expected: '999',
            },
            {
                change: 'a grant scoped to other teams refreshes',
                refreshedApiKey: { ...readableKey, scoped_teams: [999] },
                lookup: { success: true, data: { id: 456 } },
                expected: '999',
            },
        ])(
            'freezes the sessionless default across an OAuth token refresh unless $change',
            async ({ change, apiKey, refreshedApiKey, lookup, expected }) => {
                vi.useFakeTimers()
                try {
                    let currentUser = mockUser
                    const managerForToken = managersSharingCredentialStores(
                        change,
                        (token) =>
                            ({
                                config: { apiToken: token },
                                users: () => ({ me: async () => ({ success: true, data: currentUser }) }),
                                projects: () => ({ get: async () => lookup }),
                            }) as unknown as ApiClient
                    )

                    expect(await (await managerForToken('pha_first', apiKey)).getProjectId()).toBe('456')
                    currentUser = {
                        ...mockUser,
                        team: {
                            id: 999,
                            name: 'Project opened in the browser',
                            organization: 'org-1',
                            timezone: 'UTC',
                        },
                    }
                    vi.advanceTimersByTime(61 * 60 * 1000)

                    const refreshed = await managerForToken('pha_refreshed', refreshedApiKey ?? apiKey)
                    expect(await refreshed.getProjectId()).toBe(expected)
                } finally {
                    vi.useRealTimers()
                }
            }
        )

        it('checks a frozen project at most once per cache TTL and drops it once deleted', async () => {
            vi.useFakeTimers()
            try {
                let currentUser = mockUser
                let lookup: unknown = { success: true, data: { id: 456 } }
                let projectLookups = 0
                const tokenCache = new MemoryCache<State>('same-token-deleted-project')
                await tokenCache.clear()
                await tokenCache.setMany({ apiKey: readableKey, oauthClientId: 'client-1' })
                const credentialCache = new MemoryCache<CredentialDefaultsState>('credential-same-token')
                await credentialCache.clear()
                const api = {
                    config: { apiToken: 'pha_same' },
                    users: () => ({ me: async () => ({ success: true, data: currentUser }) }),
                    projects: () => ({
                        get: async () => {
                            projectLookups += 1
                            return lookup
                        },
                    }),
                } as unknown as ApiClient
                const mintedConversation = async (id: string): Promise<StateManager> => {
                    const sessionCache = new MemoryCache<SessionScopedState>(`minted-${id}`)
                    await sessionCache.clear()
                    return new StateManager(
                        tokenCache,
                        api,
                        { pin: {}, sessionScoped: true },
                        sessionCache,
                        new StateLookupCache(),
                        () => credentialCache
                    )
                }

                const projectAfter = async (id: string, elapsedMs: number): Promise<number | undefined> => {
                    vi.advanceTimersByTime(elapsedMs)
                    return (await (await mintedConversation(id)).setDefaultOrganizationAndProject()).projectId
                }

                // Seeding reads the current project, so it counts as the first check.
                expect(await projectAfter('first', 0)).toBe(456)
                expect(await projectAfter('inside-ttl', 9 * 60 * 1000)).toBe(456)
                expect(projectLookups).toBe(0)
                expect(await projectAfter('past-ttl', 2 * 60 * 1000)).toBe(456)
                expect(projectLookups).toBe(1)

                lookup = { success: false, error: notFound }
                currentUser = {
                    ...mockUser,
                    team: { id: 999, name: 'Project opened in the browser', organization: 'org-1', timezone: 'UTC' },
                }
                vi.advanceTimersByTime(11 * 60 * 1000)
                await tokenCache.set('cachedProjectFetchedAt:456', Date.now())

                expect(
                    (await (await mintedConversation('after-delete')).setDefaultOrganizationAndProject()).projectId
                ).toBe(999)
            } finally {
                vi.useRealTimers()
            }
        })

        it('reads an organization-only sessionless default again once the owner has a project', async () => {
            let currentUser: ApiUser = { ...mockUser, team: null }
            const managerForToken = managersSharingCredentialStores(
                'organization-only',
                (token) =>
                    ({
                        config: { apiToken: token },
                        users: () => ({ me: async () => ({ success: true, data: currentUser }) }),
                        organizations: () => ({
                            projects: () => ({ list: async () => ({ success: true, data: [] }) }),
                        }),
                        projects: () => ({ get: async () => ({ success: false, error: notFound }) }),
                    }) as unknown as ApiClient
            )

            await expect((await managerForToken('pha_first')).getProjectId()).rejects.toThrow()
            currentUser = {
                ...mockUser,
                team: { id: 999, name: 'New project', organization: 'org-1', timezone: 'UTC' },
            }

            expect(await (await managerForToken('pha_refreshed')).getProjectId()).toBe('999')
        })

        it("should use user's active org and team when org is in scoped list", async () => {
            const scopedOrgApiKey = {
                ...mockApiKey,
                scoped_organizations: ['org-2', 'org-1'],
            }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-1')
            expect(result.projectId).toBe(456)
        })

        it("should use first scoped org when user's active org not in scoped list", async () => {
            const scopedOrgApiKey = {
                ...mockApiKey,
                scoped_organizations: ['org-3'],
            }

            const mockApi = stateManager as any
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            // Mock the API client organization projects list call
            mockApi._api = {
                organizations: () => ({
                    projects: () => ({
                        list: vi.fn().mockResolvedValue({
                            success: true,
                            data: [{ id: 789 }],
                        }),
                    }),
                }),
            }

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-3')
            expect(result.projectId).toBe(789)
        })

        it('returns the org alone when no projects are available for the scoped org', async () => {
            const scopedOrgApiKey = {
                ...mockApiKey,
                scoped_organizations: ['org-3'],
            }

            const mockApi = stateManager as any
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)

            mockApi._api = {
                organizations: () => ({
                    projects: () => ({
                        list: vi.fn().mockResolvedValue({
                            success: true,
                            data: [],
                        }),
                    }),
                }),
            }

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-3')
            expect(result.projectId).toBeUndefined()
            expect(await cache.get('orgId')).toBe('org-3')
            expect(await cache.get('projectId')).toBeUndefined()
        })

        it('falls back to the first scoped team when the user has no active team', async () => {
            // Regression: `/api/users/@me/` returns `team: null` when the user
            // has no `current_team` (newly provisioned account, left last
            // org). Reading `.id` on the null team would 500 the whole request
            // before any tool dispatch.
            const teamScopedApiKey = {
                ...mockApiKey,
                scoped_teams: [123, 456],
            }
            const userWithoutCurrent: ApiUser = { ...mockUser, team: null, organization: null }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(teamScopedApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(userWithoutCurrent)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.projectId).toBe(123)
            expect(result.organizationId).toBeUndefined()
        })

        it('falls back to the first scoped org when the user has no active org', async () => {
            // Same regression for the org-scoped branch: reading
            // `activeOrganization.id` on null would 500 the request.
            const scopedOrgApiKey = {
                ...mockApiKey,
                scoped_organizations: ['org-3'],
            }
            const userWithoutCurrent: ApiUser = { ...mockUser, team: null, organization: null }

            const mockApi = stateManager as any
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(userWithoutCurrent)

            mockApi._api = {
                organizations: () => ({
                    projects: () => ({
                        list: vi.fn().mockResolvedValue({ success: true, data: [{ id: 789 }] }),
                    }),
                }),
            }

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-3')
            expect(result.projectId).toBe(789)
        })

        it('returns empty context when the user has no active org and the key is unscoped', async () => {
            // With nothing to anchor on (no scoped teams, no scoped orgs, no
            // current_organization) the resolver should surface a recoverable
            // missing-context state rather than crash or fabricate an org id.
            const userWithoutCurrent: ApiUser = { ...mockUser, team: null, organization: null }

            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(mockApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(userWithoutCurrent)

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBeUndefined()
            expect(result.projectId).toBeUndefined()
        })

        it('returns the org alone when the projects fetch fails', async () => {
            const scopedOrgApiKey = {
                ...mockApiKey,
                scoped_organizations: ['org-3'],
            }

            const mockApi = stateManager as any
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
            vi.spyOn(stateManager, 'getUser').mockResolvedValue(mockUser)
            const reportSpy = vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})

            mockApi._api = {
                organizations: () => ({
                    projects: () => ({
                        list: vi.fn().mockResolvedValue({
                            success: false,
                            error: new Error('Projects fetch failed'),
                        }),
                    }),
                }),
            }

            const result = await stateManager.setDefaultOrganizationAndProject()

            expect(result.organizationId).toBe('org-3')
            expect(result.projectId).toBeUndefined()
            // Unexpected failures still reach error tracking.
            expect(reportSpy).toHaveBeenCalledOnce()
        })

        it.each(['503', 'timeout', 'empty'])('recovers a session default after a project-list %s', async (failure) => {
            const sessionCache = new MemoryCache<SessionScopedState>(`default-recovery-${failure}`)
            await sessionCache.clear()
            await cache.setMany({
                apiKey: { ...mockApiKey, scoped_organizations: ['org-3', 'org-2'] },
                apiKeyFetchedAt: Date.now(),
            })
            const list = vi.fn()
            if (failure === 'timeout') {
                list.mockRejectedValueOnce(new Error('Synthetic project-list timeout'))
            } else {
                list.mockResolvedValueOnce(
                    failure === 'empty'
                        ? { success: true, data: [] }
                        : { success: false, error: new Error('Synthetic project-list 503') }
                )
            }
            list.mockResolvedValue({ success: true, data: [{ id: 789 }] })
            let currentUser = mockUser
            const api = {
                config: { apiToken: 'phx_test' },
                users: () => ({ me: async () => ({ success: true, data: currentUser }) }),
                organizations: () => ({ projects: () => ({ list }) }),
                projects: () => ({
                    get: async () => ({
                        success: false,
                        error: new Error('Project metadata is outside the active org scope'),
                    }),
                }),
            } as unknown as ApiClient
            const first = new StateManager(cache, api, { pin: {}, sessionScoped: true }, sessionCache)
            await first.setDefaultOrganizationAndProject()
            currentUser = {
                ...mockUser,
                organization: { id: 'org-2', name: 'Org 2' },
                team: { id: 999, name: 'Other project', organization: 'org-2', timezone: 'UTC' },
            }
            const next = new StateManager(cache, api, { pin: {}, sessionScoped: true, orgId: 'org-3' }, sessionCache)

            expect(await next.getProjectId()).toBe('789')
        })

        it('keeps the first recovered default and a newer switch when a delayed recovery finishes', async () => {
            const sessionCache = new MemoryCache<SessionScopedState>('default-recovery-race')
            await sessionCache.clear()
            await sessionCache.set('defaultContext', { organizationId: 'org-3' })
            let requested!: () => void
            let finish!: () => void
            const started = new Promise<void>((resolve) => {
                requested = resolve
            })
            const gate = new Promise<void>((resolve) => {
                finish = resolve
            })
            const list = vi
                .fn()
                .mockImplementationOnce(async () => {
                    requested()
                    await gate
                    return { success: true, data: [{ id: 789 }] }
                })
                .mockResolvedValue({ success: true, data: [{ id: 999 }] })
            const api = {
                config: { apiToken: 'phx_test' },
                organizations: () => ({ projects: () => ({ list }) }),
            } as unknown as ApiClient
            const snapshot = (): PinnedActiveContext => ({ pin: {}, sessionScoped: true, orgId: 'org-3' })
            const older = new StateManager(cache, api, snapshot(), sessionCache)
            const newer = new StateManager(cache, api, snapshot(), sessionCache)
            const pending = older.setDefaultOrganizationAndProject()
            await started
            try {
                await newer.setDefaultOrganizationAndProject()
                await newer.setActiveContext({ orgId: 'org-2', projectId: '222' })
            } finally {
                finish()
            }

            expect({
                resolved: await pending,
                orgId: await sessionCache.get('activeOrgId'),
                projectId: await sessionCache.get('activeProjectId'),
            }).toEqual({
                resolved: { organizationId: 'org-3', projectId: 999 },
                orgId: 'org-2',
                projectId: '222',
            })
        })

        it.each([
            {
                error: new PostHogPermissionError({ detail: 'Project access denied.', url: '', method: 'GET' }),
                captures: 0,
            },
            {
                error: new PostHogApiError({ status: 404, statusText: 'Not Found', body: '', url: '', method: 'GET' }),
                captures: 0,
            },
            {
                error: new PostHogApiError({
                    status: 429,
                    statusText: 'Too Many Requests',
                    body: '',
                    url: '',
                    method: 'GET',
                }),
                captures: 0,
            },
            {
                error: new PostHogApiError({
                    status: 503,
                    statusText: 'Service Unavailable',
                    body: '',
                    url: '',
                    method: 'GET',
                }),
                captures: 1,
            },
        ])(
            'falls back to org-only context after a failed project lookup ($error.message)',
            async ({ error, captures }) => {
                const scopedOrgApiKey = {
                    ...mockApiKey,
                    scoped_organizations: ['org-3'],
                }

                const captureException = vi.spyOn(getPostHogClient(), 'captureException').mockImplementation(() => {})
                const api = {
                    organizations: () => ({
                        projects: () => ({
                            list: vi.fn().mockResolvedValue({
                                success: false,
                                error,
                            }),
                        }),
                    }),
                } as unknown as ApiClient
                const manager = new StateManager(cache, api)
                vi.spyOn(manager, 'getApiKey').mockResolvedValue(scopedOrgApiKey)
                vi.spyOn(manager, 'getUser').mockResolvedValue(mockUser)

                const result = await manager.setDefaultOrganizationAndProject()

                expect(result.organizationId).toBe('org-3')
                expect(result.projectId).toBeUndefined()
                expect(captureException).toHaveBeenCalledTimes(captures)
            }
        )
    })

    describe('getOrgID', () => {
        it('should return cached orgId if available', async () => {
            await cache.set('orgId', 'cached-org-id')

            const result = await stateManager.getOrgID()

            expect(result).toBe('cached-org-id')
        })

        it('should call setDefaultOrganizationAndProject when not cached', async () => {
            const spy = vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: 'default-org',
                projectId: 123,
            })

            const result = await stateManager.getOrgID()

            expect(result).toBe('default-org')
            expect(spy).toHaveBeenCalledOnce()
        })

        it('falls back to project.organization for team-scoped keys that omit orgId', async () => {
            // Mirrors the team-scoped path in `_getDefaultOrganizationAndProject`
            // which intentionally returns `{ projectId }` only — getOrgID should
            // recover via the cached project.
            vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: undefined,
                projectId: 456,
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                uuid: 'uuid-456',
                name: 'My Project',
                organization: 'derived-org',
            } as any)

            const result = await stateManager.getOrgID()

            expect(result).toBe('derived-org')
        })

        it('caches the derived org id so repeat calls short-circuit', async () => {
            // Without this caching, every tool that calls getOrgID would re-hit
            // setDefaultOrganizationAndProject + getCachedOrFetchProject for a
            // team-scoped key.
            const setDefaultSpy = vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: undefined,
                projectId: 456,
            })
            const getProjectSpy = vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                uuid: 'uuid-456',
                name: 'My Project',
                organization: 'derived-org',
            } as any)

            const first = await stateManager.getOrgID()
            const second = await stateManager.getOrgID()

            expect(first).toBe('derived-org')
            expect(second).toBe('derived-org')
            expect(await cache.get('orgId')).toBe('derived-org')
            // Second call hits cache, not the resolver path.
            expect(setDefaultSpy).toHaveBeenCalledOnce()
            expect(getProjectSpy).toHaveBeenCalledOnce()
        })

        it('throws MissingOrganizationContextError when no org can be resolved', async () => {
            vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: undefined,
                projectId: undefined,
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            await expect(stateManager.getOrgID()).rejects.toMatchObject({
                name: 'MissingOrganizationContextError',
                message: expect.stringContaining('switch-organization'),
            })
        })
    })

    describe('getCachedOrFetchOrg', () => {
        it('returns undefined when no org can be resolved (does not throw)', async () => {
            // Consent checks rely on this best-effort contract.
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({
                scopes: ['organization:read'],
                scoped_organizations: [],
                scoped_teams: [],
            })
            vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: undefined,
                projectId: undefined,
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getCachedOrFetchOrg()

            expect(result).toBeUndefined()
        })

        it('skips the org fetch when the API key lacks organization:read', async () => {
            // Pre-#58726 behaviour: every MCP session init with a project-scoped
            // personal API key would 403 on `/api/organizations/{id}/` and
            // dogpile error tracking. The scope guard short-circuits before the
            // HTTP call so no exception is captured and the org is treated as
            // best-effort missing.
            await cache.set('orgId', 'org-1')
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({
                scopes: ['project:read', 'insight:read'],
                scoped_organizations: [],
                scoped_teams: [456],
            })
            const orgGet = vi.fn()
            ;(stateManager as any)._api = {
                organizations: () => ({ get: orgGet }),
            }

            const result = await stateManager.getCachedOrFetchOrg()

            expect(result).toBeUndefined()
            expect(orgGet).not.toHaveBeenCalled()
        })

        it.each([['organization:read'], ['*']])(
            'skips the org fetch for project-scoped API keys even when they carry %s',
            async (scope) => {
                await cache.set('orgId', 'org-1')
                vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({
                    scopes: [scope],
                    scoped_organizations: [],
                    scoped_teams: [456],
                })
                const orgGet = vi.fn()
                ;(stateManager as any)._api = {
                    organizations: () => ({ get: orgGet }),
                }

                const result = await stateManager.getCachedOrFetchOrg()

                expect(result).toBeUndefined()
                expect(orgGet).not.toHaveBeenCalled()
            }
        )

        it('skips org resolution for project-scoped API keys', async () => {
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({
                scopes: ['*'],
                scoped_organizations: [],
                scoped_teams: [456],
            })
            const setDefaultSpy = vi.spyOn(stateManager, 'setDefaultOrganizationAndProject')
            const getProjectSpy = vi.spyOn(stateManager, 'getCachedOrFetchProject')
            const orgGet = vi.fn()
            ;(stateManager as any)._api = {
                organizations: () => ({ get: orgGet }),
            }

            const result = await stateManager.getCachedOrFetchOrg()

            expect(result).toBeUndefined()
            expect(setDefaultSpy).not.toHaveBeenCalled()
            expect(getProjectSpy).not.toHaveBeenCalled()
            expect(orgGet).not.toHaveBeenCalled()
        })

        it.each([['organization:read'], ['organization:write'], ['*']])(
            'fetches the org when the API key carries %s',
            async (scope) => {
                await cache.set('orgId', 'org-1')
                vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({
                    scopes: [scope],
                    scoped_organizations: [],
                    scoped_teams: [],
                })
                const orgGet = vi.fn().mockResolvedValue({
                    success: true,
                    data: { id: 'org-1', name: 'Org 1' },
                })
                ;(stateManager as any)._api = {
                    organizations: () => ({ get: orgGet }),
                }

                const result = await stateManager.getCachedOrFetchOrg()

                expect(orgGet).toHaveBeenCalledWith({ orgId: 'org-1' })
                expect(result).toMatchObject({ id: 'org-1', name: 'Org 1' })
            }
        )
    })

    describe('getAiConsentGiven', () => {
        it.each([
            [true, true],
            [false, false],
            [null, false],
        ])('reads consent from the project when the org is unreachable (flag %s)', async (flag, expected) => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                ...mockUser,
                organization: { id: 'org-other', name: 'Other Org', is_ai_data_processing_approved: !expected },
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                organization: 'org-1',
                is_ai_data_processing_approved: flag,
            } as any)

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBe(expected)
        })

        it.each([
            [true, true],
            [false, false],
            [null, false],
        ])('returns consent from the fetched org when the org is resolvable (flag %s)', async (flag, expected) => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue({
                id: 'org-1',
                name: 'Org 1',
                is_ai_data_processing_approved: flag,
            } as any)
            const userSpy = vi.spyOn(stateManager, 'getCachedOrFetchUser')

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBe(expected)
            expect(userSpy).not.toHaveBeenCalled()
        })

        it.each([
            [true, true],
            [false, false],
        ])(
            'falls back to users/@me consent when the org is unreachable and the current org owns the active project (flag %s)',
            async (flag, expected) => {
                // Team-scoped tokens (e.g. sandbox OAuth tokens) can never fetch
                // `/api/organizations/{id}/`, so getCachedOrFetchOrg yields undefined.
                vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
                vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                    ...mockUser,
                    organization: { id: 'org-1', name: 'Org 1', is_ai_data_processing_approved: flag },
                })
                vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                    id: 456,
                    organization: 'org-1',
                } as any)

                const result = await stateManager.getAiConsentGiven()

                expect(result).toBe(expected)
            }
        )

        it("returns undefined when the user's current org does not own the active project", async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                ...mockUser,
                organization: { id: 'org-other', name: 'Other Org', is_ai_data_processing_approved: true },
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                organization: 'org-1',
            } as any)

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBeUndefined()
        })

        it('returns undefined when the user has no current org', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({ ...mockUser, organization: null })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                organization: 'org-1',
            } as any)

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBeUndefined()
        })

        it('returns undefined when no project is resolvable', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                ...mockUser,
                organization: { id: 'org-1', name: 'Org 1', is_ai_data_processing_approved: true },
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBeUndefined()
        })

        it('returns undefined (fail closed) when the fallback fetches throw', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockRejectedValue(new Error('boom'))
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getAiConsentGiven()

            expect(result).toBeUndefined()
        })
    })

    describe('getMcpReadOnly', () => {
        it.each([true, false])('reads read_only_mcp_access %s from the fetched org', async (readOnly) => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue({
                id: 'org-1',
                name: 'Org 1',
                read_only_mcp_access: readOnly,
            } as any)

            expect(await stateManager.getMcpReadOnly()).toBe(readOnly)
        })
    })

    describe('getAvailableFeatures', () => {
        it('returns available_product_features keys from the fetched org when the org is resolvable', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue({
                id: 'org-1',
                name: 'Org 1',
                available_product_features: [{ key: 'audit_logs' }, { key: 'sso' }],
            } as any)
            const userSpy = vi.spyOn(stateManager, 'getCachedOrFetchUser')

            const result = await stateManager.getAvailableFeatures()

            expect(result).toEqual(['audit_logs', 'sso'])
            expect(userSpy).not.toHaveBeenCalled()
        })

        it('returns an empty array (not undefined) when the org has no entitled features', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue({
                id: 'org-1',
                name: 'Org 1',
                available_product_features: [],
            } as any)
            const userSpy = vi.spyOn(stateManager, 'getCachedOrFetchUser')

            const result = await stateManager.getAvailableFeatures()

            expect(result).toEqual([])
            expect(userSpy).not.toHaveBeenCalled()
        })

        it('treats a null available_product_features from the fetched org as no features, not a fallback trigger', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue({
                id: 'org-1',
                name: 'Org 1',
                available_product_features: null,
            } as any)
            const userSpy = vi.spyOn(stateManager, 'getCachedOrFetchUser')

            const result = await stateManager.getAvailableFeatures()

            expect(result).toEqual([])
            expect(userSpy).not.toHaveBeenCalled()
        })

        it('falls back to users/@me features when the org is unreachable and the current org owns the active project', async () => {
            // Team-scoped tokens (e.g. sandbox OAuth tokens) can never fetch
            // `/api/organizations/{id}/`, so getCachedOrFetchOrg yields undefined.
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                ...mockUser,
                organization: {
                    id: 'org-1',
                    name: 'Org 1',
                    available_product_features: [{ key: 'audit_logs' }],
                },
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                organization: 'org-1',
            } as any)

            const result = await stateManager.getAvailableFeatures()

            expect(result).toEqual(['audit_logs'])
        })

        it('returns undefined when the org has no readable entitlements and no fallback applies', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockResolvedValue({
                ...mockUser,
                organization: { id: 'org-other', name: 'Other Org' },
            })
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                organization: 'org-1',
            } as any)

            const result = await stateManager.getAvailableFeatures()

            expect(result).toBeUndefined()
        })

        it('returns undefined (fail open) when the fallback fetches throw', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchOrg').mockResolvedValue(undefined)
            vi.spyOn(stateManager, 'getCachedOrFetchUser').mockRejectedValue(new Error('boom'))
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getAvailableFeatures()

            expect(result).toBeUndefined()
        })
    })

    describe('getProjectId', () => {
        it('should return cached projectId if available', async () => {
            await cache.set('projectId', 'cached-project-id')

            const result = await stateManager.getProjectId()

            expect(result).toBe('cached-project-id')
        })

        it('should call setDefaultOrganizationAndProject when not cached', async () => {
            const spy = vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: 'default-org',
                projectId: 789,
            })

            const result = await stateManager.getProjectId()

            expect(result).toBe('789')
            expect(spy).toHaveBeenCalledOnce()
        })

        it('throws MissingProjectContextError when no default project can be resolved', async () => {
            vi.spyOn(stateManager, 'setDefaultOrganizationAndProject').mockResolvedValue({
                organizationId: 'org-only',
                projectId: undefined,
            })

            await expect(stateManager.getProjectId()).rejects.toMatchObject({
                name: 'MissingProjectContextError',
                organizationId: 'org-only',
                message: expect.stringContaining('switch-project'),
            })
        })
    })

    it.each([
        {
            read: 'succeeds',
            response: { success: true, data: { id: 42, name: 'fresh', ingested_event: true } },
            expected: 'fresh',
        },
        {
            read: 'fails',
            response: { success: false, error: new Error('Synthetic permission denied') },
            expected: 'Synthetic permission denied',
        },
    ])(
        'reads the project from the API when a fresh copy is cached, and throws when the read $read',
        async ({ response, expected }) => {
            await cache.set('projectId', '42')
            await cache.set('cachedProject:42', { id: 42, name: 'cached', ingested_event: false } as any)
            await cache.set('cachedProjectFetchedAt:42', Date.now())
            ;(stateManager as any)._api = { projects: () => ({ get: async () => response }) }

            const outcome = await stateManager.fetchProject().then(
                (project) => project.name,
                (error: Error) => error.message
            )

            expect(outcome).toBe(expected)
        }
    )

    describe('getOrFetchOrgDataFreshness', () => {
        beforeEach(async () => {
            vi.useFakeTimers()
            vi.spyOn(stateManager, 'getApiKey').mockResolvedValue({ ...mockApiKey, scopes: ['organization:read'] })
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            await cache.set('orgId', 'org-1')
        })

        afterEach(() => {
            vi.useRealTimers()
        })

        const answer = (freshness: string): { results: Record<string, unknown>[] } => ({
            results: [{ team_id: 1, freshness, last_data_at: null, sources: [] }],
        })

        it('re-reads an organization without data after a minute, and keeps one with data for ten minutes', async () => {
            const request = vi
                .fn()
                .mockResolvedValueOnce(answer('never'))
                .mockResolvedValueOnce(answer('live'))
                .mockResolvedValueOnce(answer('stale'))
            ;(stateManager as any)._api = { request }

            const reads = [await stateManager.getOrFetchOrgDataFreshness()]
            vi.advanceTimersByTime(61 * 1000)
            reads.push(await stateManager.getOrFetchOrgDataFreshness())
            vi.advanceTimersByTime(9 * 60 * 1000)
            reads.push(await stateManager.getOrFetchOrgDataFreshness())

            expect(reads.map((read) => read?.[0]?.freshness)).toEqual(['never', 'live', 'live'])
            expect(request).toHaveBeenCalledWith(
                expect.objectContaining({ path: '/api/organizations/org-1/teams/data_freshness/' })
            )
        })

        it('drops a cached answer without data when its refresh fails', async () => {
            const request = vi
                .fn()
                .mockResolvedValueOnce(answer('never'))
                .mockRejectedValueOnce(new Error('Synthetic data freshness failure'))
            ;(stateManager as any)._api = { request }

            await stateManager.getOrFetchOrgDataFreshness()
            vi.advanceTimersByTime(61 * 1000)

            expect(await stateManager.getOrFetchOrgDataFreshness()).toBeUndefined()
        })
    })

    describe('getOrFetchCached (via getOrFetchGroupTypes)', () => {
        const projectId = '42'

        it('should fetch and cache on first call', async () => {
            const mockGroupTypes = [{ group_type: 'company', group_type_index: 0 }]
            const mockApi = stateManager as any
            mockApi._api = {
                getGroupTypes: vi.fn().mockResolvedValue(mockGroupTypes),
            }

            const result = await stateManager.getOrFetchGroupTypes(projectId)

            expect(result).toEqual(mockGroupTypes)
            expect(await cache.get(`groupTypes:${projectId}` as any)).toEqual(mockGroupTypes)
            expect(await cache.get(`groupTypesFetchedAt:${projectId}` as any)).toEqual(expect.any(Number))
        })

        it('should return cached value without re-fetching when not stale', async () => {
            const mockGroupTypes = [{ group_type: 'company', group_type_index: 0 }]
            await cache.set(`groupTypes:${projectId}` as any, mockGroupTypes as any)
            await cache.set(`groupTypesFetchedAt:${projectId}` as any, Date.now() as any)

            const getGroupTypes = vi.fn()
            const mockApi = stateManager as any
            mockApi._api = { getGroupTypes }

            const result = await stateManager.getOrFetchGroupTypes(projectId)

            expect(result).toEqual(mockGroupTypes)
            expect(getGroupTypes).not.toHaveBeenCalled()
        })

        it('should not retry a failed fetch within the cache TTL (negative caching)', async () => {
            const getGroupTypes = vi.fn().mockRejectedValue(new Error('API error'))
            const mockApi = stateManager as any
            mockApi._api = { getGroupTypes }

            const first = await stateManager.getOrFetchGroupTypes(projectId)
            expect(first).toBeUndefined()
            expect(getGroupTypes).toHaveBeenCalledOnce()

            const second = await stateManager.getOrFetchGroupTypes(projectId)
            expect(second).toBeUndefined()
            expect(getGroupTypes).toHaveBeenCalledOnce()
        })

        it('should retry after the cache TTL expires', async () => {
            const getGroupTypes = vi.fn().mockRejectedValue(new Error('API error'))
            const mockApi = stateManager as any
            mockApi._api = { getGroupTypes }

            await stateManager.getOrFetchGroupTypes(projectId)
            expect(getGroupTypes).toHaveBeenCalledOnce()

            await cache.set(`groupTypesFetchedAt:${projectId}` as any, (Date.now() - 11 * 60 * 1000) as any)

            await stateManager.getOrFetchGroupTypes(projectId)
            expect(getGroupTypes).toHaveBeenCalledTimes(2)
        })

        it('should return undefined (not stale data) when fetch succeeds then later fails', async () => {
            const mockGroupTypes = [{ group_type: 'company', group_type_index: 0 }]
            const getGroupTypes = vi
                .fn()
                .mockResolvedValueOnce(mockGroupTypes)
                .mockRejectedValueOnce(new Error('API error'))
            const mockApi = stateManager as any
            mockApi._api = { getGroupTypes }

            const first = await stateManager.getOrFetchGroupTypes(projectId)
            expect(first).toEqual(mockGroupTypes)

            await cache.set(`groupTypesFetchedAt:${projectId}` as any, (Date.now() - 11 * 60 * 1000) as any)

            const second = await stateManager.getOrFetchGroupTypes(projectId)
            expect(second).toEqual(mockGroupTypes)
        })
    })

    // A false field removes search guidance, so only a successful read may produce it.
    describe('getOrFetchBusinessKnowledgeContent', () => {
        it.each<[string, unknown, BusinessKnowledgeContent | undefined]>([
            ['content', { has_sources: true, has_repositories: false }, { hasSources: true, hasRepositories: false }],
            ['a malformed body as unknown', {}, { hasSources: undefined, hasRepositories: undefined }],
            ['a failed read as unknown', new Error('Synthetic availability failure'), undefined],
        ])('reads %s', async (_name, response, expected) => {
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            const request = vi.fn(() =>
                response instanceof Error ? Promise.reject(response) : Promise.resolve(response)
            )
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toEqual(expected)
            expect(request).toHaveBeenCalledWith(expect.objectContaining({ signal: expect.any(AbortSignal) }))
        })

        describe('with an empty answer cached', () => {
            const empty = { hasSources: false, hasRepositories: false }
            let request: ReturnType<typeof vi.fn>

            beforeEach(async () => {
                vi.useFakeTimers()
                request = vi
                    .fn()
                    .mockResolvedValueOnce({ has_sources: false, has_repositories: false })
                    .mockResolvedValueOnce({ has_sources: true, has_repositories: false })
                ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }
                expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toEqual(empty)
            })

            afterEach(() => {
                vi.useRealTimers()
            })

            it('keeps it for 59 minutes', async () => {
                vi.advanceTimersByTime(59 * 60 * 1000)

                expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toEqual(empty)
            })

            it('reads as unknown after a failed refresh, and retries a minute later', async () => {
                vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
                request.mockReset()
                request
                    .mockRejectedValueOnce(new Error('Synthetic availability failure'))
                    .mockResolvedValueOnce({ has_sources: true, has_repositories: false })
                vi.advanceTimersByTime(61 * 60 * 1000)

                expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toBeUndefined()
                vi.advanceTimersByTime(59 * 1000)
                expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toBeUndefined()
                vi.advanceTimersByTime(2 * 1000)

                expect(await stateManager.getOrFetchBusinessKnowledgeContent('42')).toEqual({
                    hasSources: true,
                    hasRepositories: false,
                })
            })

            it('reads it again once it is cleared', async () => {
                await stateManager.clearBusinessKnowledgeContent('42')
                const nextRequest = new StateManager(cache, (stateManager as any)._api)

                expect(await nextRequest.getOrFetchBusinessKnowledgeContent('42')).toEqual({
                    hasSources: true,
                    hasRepositories: false,
                })
            })
        })
    })

    describe('getOrFetchMetricCatalog', () => {
        afterEach(() => {
            vi.useRealTimers()
        })

        it('keeps an empty catalog for an hour, then re-reads it so a newly saved metric counts', async () => {
            vi.useFakeTimers()
            const request = vi
                .fn()
                .mockResolvedValueOnce({ has_metrics: false })
                .mockResolvedValueOnce({ has_metrics: true })
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchMetricCatalog('42')).toEqual({ hasMetrics: false })
            vi.advanceTimersByTime(59 * 60 * 1000)
            expect(await stateManager.getOrFetchMetricCatalog('42')).toEqual({ hasMetrics: false })
            vi.advanceTimersByTime(61 * 1000)

            expect(await stateManager.getOrFetchMetricCatalog('42')).toEqual({ hasMetrics: true })
            expect(request).toHaveBeenCalledWith(
                expect.objectContaining({ path: '/api/projects/42/data_catalog/metric_availability/' })
            )
        })

        it('drops a cached empty catalog when its refresh fails, and retries a minute later', async () => {
            vi.useFakeTimers()
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            const request = vi
                .fn()
                .mockResolvedValueOnce({ has_metrics: false })
                .mockRejectedValueOnce(new Error('Synthetic metric availability failure'))
                .mockResolvedValueOnce({ has_metrics: true })
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchMetricCatalog('42')).toEqual({ hasMetrics: false })
            vi.advanceTimersByTime(60 * 60 * 1000 + 1000)

            expect(await stateManager.getOrFetchMetricCatalog('42')).toBeUndefined()
            vi.advanceTimersByTime(59 * 1000)
            expect(await stateManager.getOrFetchMetricCatalog('42')).toBeUndefined()
            vi.advanceTimersByTime(2 * 1000)

            expect(await stateManager.getOrFetchMetricCatalog('42')).toEqual({ hasMetrics: true })
        })

        it('reads a failed lookup as unknown', async () => {
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            const request = vi.fn(() => Promise.reject(new Error('Synthetic metric availability failure')))
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchMetricCatalog('42')).toBeUndefined()
        })
    })

    describe('getOrFetchInboxForYouCount', () => {
        afterEach(() => {
            vi.useRealTimers()
        })

        it('keeps a count for 30 minutes, then reads it again', async () => {
            vi.useFakeTimers()
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            let waiting = 3
            // Answers only on the count endpoint's path, so a read of any other path shows as no count.
            const request = vi.fn(async ({ path }: { path: string }) => {
                if (path !== '/api/projects/42/signals/reports/for_you_count/') {
                    throw new Error(`Synthetic unknown path ${path}`)
                }
                return { count: waiting }
            })
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchInboxForYouCount('42')).toBe(3)
            waiting = 0
            vi.advanceTimersByTime(29 * 60 * 1000)
            expect(await stateManager.getOrFetchInboxForYouCount('42')).toBe(3)
            vi.advanceTimersByTime(61 * 1000)

            expect(await stateManager.getOrFetchInboxForYouCount('42')).toBe(0)
        })

        it.each<[string, unknown]>([
            ['a failed refresh', new Error('Synthetic inbox count failure')],
            ['a count that is not a whole number', { count: '3' }],
        ])('drops the cached count after %s', async (_name, refreshed) => {
            vi.useFakeTimers()
            vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            const request = vi
                .fn()
                .mockResolvedValueOnce({ count: 3 })
                .mockImplementationOnce(() =>
                    refreshed instanceof Error ? Promise.reject(refreshed) : Promise.resolve(refreshed)
                )
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            expect(await stateManager.getOrFetchInboxForYouCount('42')).toBe(3)
            vi.advanceTimersByTime(30 * 60 * 1000 + 1000)

            expect(await stateManager.getOrFetchInboxForYouCount('42')).toBeUndefined()
        })
    })

    describe('getOrFetchIntegrationKinds', () => {
        const projectId = '42'

        it('returns undefined without calling the API when the key lacks integration:read', async () => {
            await cache.set('apiKey', { scopes: ['project:read'], scoped_organizations: [], scoped_teams: [] })
            const request = vi.fn()
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            const result = await stateManager.getOrFetchIntegrationKinds(projectId)

            expect(result).toBeUndefined()
            expect(request).not.toHaveBeenCalled()
        })

        it('fetches, dedupes, and sorts integration kinds when the scope is present', async () => {
            await cache.set('apiKey', { scopes: ['integration:read'], scoped_organizations: [], scoped_teams: [] })
            const request = vi.fn().mockResolvedValue({
                results: [{ kind: 'slack' }, { kind: 'github' }, { kind: 'github' }],
            })
            ;(stateManager as any)._api = { config: { apiToken: 'phx_test' }, request }

            const result = await stateManager.getOrFetchIntegrationKinds(projectId)

            expect(result).toEqual(['github', 'slack'])
            expect(request).toHaveBeenCalledWith(
                expect.objectContaining({
                    method: 'GET',
                    path: `/api/projects/${projectId}/integrations/`,
                    timeoutMs: 10 * 1000,
                })
            )
        })

        it.each([
            [
                'a timeout',
                new PostHogTransportError({
                    url: 'https://us.posthog.com/api/projects/42/integrations/',
                    method: 'GET',
                    attempts: 1,
                    retryable: true,
                    cause: new DOMException('No response within 10 seconds', 'TimeoutError'),
                }),
                false,
            ],
            [
                'an HTTP 500',
                new PostHogApiError({
                    status: 500,
                    statusText: 'Internal Server Error',
                    body: '',
                    url: 'https://us.posthog.com/api/projects/42/integrations/',
                    method: 'GET',
                }),
                true,
            ],
        ])('returns the cached kinds on %s', async (_name, error, reported) => {
            await cache.set('apiKey', { scopes: ['integration:read'], scoped_organizations: [], scoped_teams: [] })
            await cache.set('apiKeyFetchedAt', Date.now())
            await cache.set(`integrationKinds:${projectId}` as any, ['github'] as any)
            const reportSpy = vi.spyOn(stateManager as any, '_reportException').mockImplementation(() => {})
            ;(stateManager as any)._api = {
                config: { apiToken: 'phx_test' },
                request: vi.fn().mockRejectedValue(error),
            }

            const result = await stateManager.getOrFetchIntegrationKinds(projectId)

            expect(result).toEqual(['github'])
            expect(reportSpy).toHaveBeenCalledTimes(reported ? 1 : 0)
        })
    })

    describe('getAnalyticsContext', () => {
        it('returns organization, project, UUID, and name from the cached project', async () => {
            await cache.set('orgId', 'org-1')
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                uuid: 'project-uuid-456',
                name: 'My Project',
                organization: 'org-1',
            } as any)

            const result = await stateManager.getAnalyticsContext()

            expect(result).toEqual({
                organizationId: 'org-1',
                projectId: '456',
                projectUuid: 'project-uuid-456',
                projectName: 'My Project',
            })
        })

        it('falls back to project.organization when orgId is not yet cached', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue({
                id: 456,
                uuid: 'project-uuid-456',
                name: 'My Project',
                organization: 'org-2',
            } as any)

            const result = await stateManager.getAnalyticsContext()

            expect(result).toEqual({
                organizationId: 'org-2',
                projectId: '456',
                projectUuid: 'project-uuid-456',
                projectName: 'My Project',
            })
        })

        it('omits project fields when no project is cached or fetchable', async () => {
            await cache.set('orgId', 'org-1')
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getAnalyticsContext()

            expect(result).toEqual({ organizationId: 'org-1' })
        })

        it('returns empty object when neither org nor project is available', async () => {
            vi.spyOn(stateManager, 'getCachedOrFetchProject').mockResolvedValue(undefined)

            const result = await stateManager.getAnalyticsContext()

            expect(result).toEqual({})
        })
    })
})
