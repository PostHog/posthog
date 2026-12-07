import { describe, expect, it } from 'vitest'

import { hasScope } from '@/lib/api'
import { OAUTH_SCOPES_HIDDEN, OAUTH_SCOPES_SUPPORTED } from '@/lib/constants'
import type { EvaluatedFlags } from '@/lib/posthog/flags'
import { SessionManager } from '@/lib/SessionManager'
import { getToolsFromContext } from '@/tools'
import {
    getAdvertisedOAuthScopes,
    getFlagGatedTools,
    getHeldTools,
    getToolDefinitions,
    getRequiredFeatureFlags,
    getToolsForFeatures,
    type ToolDefinition,
    type ToolDefinitions,
    toolPassesEntitlementGate,
    toolPassesFlagGate,
} from '@/tools/toolDefinitions'
import type { Context } from '@/tools/types'

/**
 * Returns every tool name that opts in to `always_available: true`.
 * Tests use this to assert that filtered results never drop these tools,
 * without hard-coding the exact set (which grows as utility tools are added).
 */
const collectAlwaysAvailableToolNames = (): string[] =>
    Object.entries(getToolDefinitions())
        .filter(([_, def]: [string, ToolDefinition]) => def.always_available === true)
        .map(([name]) => name)

describe('Tool Filtering - Features', () => {
    it.each([
        { scopes: ['alert:read', 'error_tracking:read'], flag: true, read: true, write: false },
        { scopes: ['alert:write', 'error_tracking:write'], flag: true, read: true, write: true },
        { scopes: ['alert:write', 'external_data_source:write'], flag: true, read: false, write: false },
        { scopes: ['alert:write', 'error_tracking:write'], flag: false, read: false, write: false },
    ])('gates native Error tracking alerts by source access and rollout: %j', async ({ scopes, flag, read, write }) => {
        const tools = await getToolsFromContext(createMockContext(scopes), {
            featureFlags: { 'platform-alerts-source-error-tracking': flag, 'platform-alerts-source-warehouse': true },
        })
        const names = tools.map(({ name }) => name)
        expect(names.includes('error-tracking-platform-alerts-list')).toBe(read)
        expect(names.includes('error-tracking-platform-alerts-destinations-list')).toBe(read)
        expect(names.includes('error-tracking-platform-alerts-create')).toBe(write)
        expect(names.includes('error-tracking-platform-alerts-partial-update')).toBe(write)
        expect(names.includes('error-tracking-platform-alerts-destinations-create')).toBe(write)
    })

    it('email sender tools need no rollout flag', async () => {
        const tools = await getToolsFromContext(createMockContext(['integration:write']), { featureFlags: {} })
        const names = tools.map((tool) => tool.name)
        expect(names).toEqual(
            expect.arrayContaining([
                'integrations-email-partial-update',
                'integrations-domain-connect-check-retrieve',
                'integrations-domain-connect-apply-url-create',
                'integrations-list',
            ])
        )
    })
    it.each([
        { scopes: ['llm_analytics:read'], enabled: true, visible: true },
        { scopes: ['offline_evaluation_ingestion:write'], enabled: true, visible: false },
        { scopes: ['llm_analytics:read'], enabled: false, visible: false },
        { scopes: ['llm_analytics:read'], enabled: undefined, visible: false },
    ])('composite validation requires scorer read access and rollout: %j', async ({ scopes, enabled, visible }) => {
        const tools = await getToolsFromContext(createMockContext(scopes), {
            featureFlags: enabled === undefined ? {} : { 'ai-observability-composite-validation': enabled },
        })
        expect(tools.some((tool) => tool.name === 'llma-score-definition-validate')).toBe(visible)
    })

    it.each([
        { scopes: ['evaluation:read'], metadata: true, scores: false, upload: false },
        {
            scopes: ['evaluation:read', 'llm_analytics:read'],
            metadata: true,
            scores: true,
            upload: false,
        },
        { scopes: ['offline_evaluation_ingestion:write'], metadata: false, scores: false, upload: true },
    ])('offline tools preserve read/write scope separation: %j', async ({ scopes, metadata, scores, upload }) => {
        const tools = await getToolsFromContext(createMockContext(scopes))
        const names = tools.map((tool) => tool.name)
        expect(names.includes('llma-offline-experiment-item-payload-get')).toBe(metadata)
        expect(names.includes('llma-offline-experiment-scorer-summary-list')).toBe(scores)
        expect(names.includes('llma-offline-experiment-upload')).toBe(upload)
    })

    it.each([false, true])('hides run-start tools from sandbox tokens: %s', async (sandbox) => {
        const context = {
            stateManager: {
                getApiKey: async () => ({
                    scopes: ['task:read', 'task:write', ...(sandbox ? ['internal_run:read'] : [])],
                }),
                getAiConsentGiven: async () => true,
            },
        } as unknown as Context
        const tools = await getToolsFromContext(context, {
            featureFlags: { tasks: true, 'tasks-mcp-agent-run-start': true },
        })
        const names = tools.map((tool) => tool.name)
        expect(names).toContain('tasks-create')
        expect(names.includes('tasks-create-and-run')).toBe(!sandbox)
        expect(names.includes('tasks-run-create')).toBe(!sandbox)
    })

    it('does not advertise run-start tools before rollout', () => {
        const names = getToolsForFeatures({ featureFlags: { tasks: true, 'tasks-mcp-agent-run-start': false } })
        expect(names).toContain('tasks-create')
        expect(names).not.toContain('tasks-create-and-run')
        expect(names).not.toContain('tasks-run-create')
    })
    const featureTests = [
        {
            features: undefined,
            description: 'all tools when no features specified',
            expectedTools: [
                'feature-flag-get-definition',
                'dashboard-create',
                'insights-list',
                'organizations-list',
                'organization-get',
            ],
        },
        {
            features: [],
            description: 'all tools when empty array passed',
            expectedTools: ['feature-flag-get-definition', 'dashboard-create'],
        },
        {
            features: ['flags'],
            description: 'flag tools only',
            expectedTools: [
                'feature-flag-get-definition',
                'feature-flag-get-all',
                'create-feature-flag',
                'update-feature-flag',
                'delete-feature-flag',
            ],
        },
        {
            features: ['dashboards', 'product_analytics'],
            description: 'dashboard and insight tools',
            expectedTools: ['dashboard-create', 'dashboards-get-all', 'insights-list', 'insight-create'],
        },
        {
            features: ['workspace'],
            description: 'workspace tools',
            expectedTools: ['switch-organization', 'projects-get', 'switch-project'],
        },
        {
            features: ['error_tracking'],
            description: 'error tracking tools (underscore)',
            expectedTools: ['query-error-tracking-issues-list', 'query-error-tracking-issue'],
        },
        {
            features: ['error-tracking'],
            description: 'error tracking tools (hyphen, normalized)',
            expectedTools: ['query-error-tracking-issues-list', 'query-error-tracking-issue'],
        },
        {
            features: ['experiments'],
            description: 'experiment tools',
            expectedTools: ['experiment-list'],
        },
        {
            features: ['llm_analytics'],
            description: 'AI observability tools (underscore)',
            expectedTools: ['get-llm-total-costs-for-project'],
        },
        {
            features: ['llm-analytics'],
            description: 'AI observability tools (hyphen, normalized)',
            expectedTools: ['get-llm-total-costs-for-project'],
        },
        {
            features: ['docs'],
            description: 'documentation tools',
            expectedTools: ['docs-search'],
        },
        {
            features: ['invalid', 'flags'],
            description: 'valid tools when mixed with invalid features',
            expectedTools: ['feature-flag-get-definition'],
        },
        {
            features: ['invalid', 'unknown'],
            description: 'empty array for only invalid features',
            expectedTools: [],
        },
    ]

    describe('getToolsForFeatures', () => {
        it.each(featureTests)('should return $description', ({ features, expectedTools }) => {
            const tools = getToolsForFeatures({ features })

            for (const tool of expectedTools) {
                expect(tools).toContain(tool)
            }
        })

        it('should expose all annotation tools', () => {
            const tools = getToolsForFeatures({ features: ['annotations'] })

            expect(tools).toContain('annotation-create')
            expect(tools).toContain('annotation-delete')
            expect(tools).toContain('annotations-list')
            expect(tools).toContain('annotation-retrieve')
        })
    })
})

describe('Tool Filtering - Tools Allowlist', () => {
    describe('getToolsForFeatures with tools', () => {
        it('should return all tools when tools is undefined', () => {
            const allTools = getToolsForFeatures({})
            const withUndefinedTools = getToolsForFeatures({ tools: undefined })
            expect(withUndefinedTools).toEqual(allTools)
        })

        it('should return all tools when tools is empty array', () => {
            const allTools = getToolsForFeatures({})
            const withEmptyTools = getToolsForFeatures({ tools: [] })
            expect(withEmptyTools).toEqual(allTools)
        })

        it('should return only specified tools (plus always_available tools)', () => {
            const tools = getToolsForFeatures({
                tools: ['dashboard-get', 'dashboard-create'],
            })
            expect(tools).toContain('dashboard-get')
            expect(tools).toContain('dashboard-create')

            // always_available tools are included alongside the allowlist regardless of order.
            const alwaysAvailableTools = collectAlwaysAvailableToolNames()
            expect(tools).toContain('agent-feedback')

            // Every extra tool beyond the explicit allowlist must be always_available.
            const extras = tools.filter((name) => !['dashboard-get', 'dashboard-create'].includes(name))
            for (const extra of extras) {
                expect(alwaysAvailableTools).toContain(extra)
            }
        })

        it('should return only always_available tools for nonexistent tool names', () => {
            const tools = getToolsForFeatures({
                tools: ['nonexistent-tool'],
            })
            const alwaysAvailableTools = collectAlwaysAvailableToolNames()

            // The result is exactly the always_available set (order-independent).
            expect(tools).toContain('agent-feedback')
            expect(new Set(tools)).toEqual(new Set(alwaysAvailableTools))
        })

        it('should always include agent-feedback even when feature filter matches no tools', () => {
            const tools = getToolsForFeatures({
                features: ['nonexistent-feature'],
            })
            expect(tools).toContain('agent-feedback')
        })

        it('should include agent-feedback regardless of feature flags', () => {
            // agent-feedback is always_available and no longer flag-gated — it is
            // present whether or not any feature flags are evaluated.
            expect(getToolsForFeatures({})).toContain('agent-feedback')
            expect(getToolsForFeatures({ featureFlags: {} })).toContain('agent-feedback')
        })

        it('should union with features (OR) when both are provided', () => {
            const tools = getToolsForFeatures({ features: ['flags'], tools: ['dashboard-get'] })

            // Should include flag tools from features
            expect(tools).toContain('feature-flag-get-definition')
            expect(tools).toContain('feature-flag-get-all')

            // Should also include the explicitly named tool
            expect(tools).toContain('dashboard-get')

            // Should not include unrelated tools
            expect(tools).not.toContain('insights-list')
        })

        it('should still apply readOnly on top of tools filter', () => {
            const tools = getToolsForFeatures({ tools: ['dashboard-get', 'dashboard-create'], readOnly: true })

            expect(tools).toContain('dashboard-get')
            expect(tools).not.toContain('dashboard-create')
        })

        it('should still apply aiConsentGiven on top of tools filter', () => {
            const withoutConsent = getToolsForFeatures({
                tools: ['dashboard-get', 'llma-summarization-create'],
                aiConsentGiven: false,
            })
            expect(withoutConsent).toContain('dashboard-get')
            expect(withoutConsent).not.toContain('llma-summarization-create')

            const withConsent = getToolsForFeatures({
                tools: ['dashboard-get', 'llma-summarization-create'],
                aiConsentGiven: true,
            })
            expect(withConsent).toContain('dashboard-get')
            expect(withConsent).toContain('llma-summarization-create')
        })
    })

    it('should combine tools with excludeTools via getToolsFromContext', async () => {
        const context = createMockContext(['*'])
        const tools = await getToolsFromContext(context, {
            tools: ['dashboard-get', 'dashboard-create', 'dashboard-delete'],
            excludeTools: ['dashboard-delete'],
        })
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('dashboard-get')
        expect(toolNames).toContain('dashboard-create')
        expect(toolNames).not.toContain('dashboard-delete')
    })
})

const createMockContext = (
    scopes: string[],
    getUser?: () => Promise<{ is_staff?: boolean }>,
    apiKeyExtra?: { scoped_teams?: number[]; scoped_organizations?: string[] }
): Context => ({
    api: {} as any,
    cache: {} as any,
    env: {
        MCP_APPS_BASE_URL: undefined,
        POSTHOG_ANALYTICS_API_KEY: undefined,
        POSTHOG_ANALYTICS_HOST: undefined,
        POSTHOG_API_BASE_URL: undefined,
        POSTHOG_PUBLIC_URL: undefined,
        POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: undefined,
        POSTHOG_UI_APPS_TOKEN: undefined,
    },
    stateManager: {
        getApiKey: async () => ({ scopes, ...apiKeyExtra }),
        getAiConsentGiven: async () => undefined,
        getUser:
            getUser ??
            (async () => {
                throw new Error('users/@me not available')
            }),
    } as any,
    sessionManager: new SessionManager({} as any),
    getDistinctId: async () => 'test-distinct-id',
    trackEvent: async () => {},
})

describe('Tool Filtering - API Scopes', () => {
    it.each([
        { scopes: ['*'], visible: false },
        { scopes: ['signal_scout_internal:write'], visible: false },
        { scopes: ['signal_scout_report:write'], visible: false },
        { scopes: ['signal_scout_monitoring:write'], visible: true },
    ])('restricts Monitoring submission to its run capability: %j', async ({ scopes, visible }) => {
        const tools = await getToolsFromContext(createMockContext(scopes))
        expect(tools.some((tool) => tool.name === 'scout-monitoring-result-submit')).toBe(visible)
    })

    it.each([
        { scopes: ['task:write'], rollout: true, visible: false },
        { scopes: ['query:read'], rollout: true, visible: false },
        { scopes: ['task:write', 'query:read'], rollout: true, legacyRollout: false, visible: true },
        { scopes: ['task:write', 'query:write'], rollout: true, visible: true },
        { scopes: ['task:write', 'query:read'], rollout: false, visible: false },
        { scopes: ['task:write', 'query:read'], rollout: undefined, visible: false },
    ])(
        'metric replacement requires query access and rollout: %j',
        async ({ scopes, rollout, legacyRollout = true, visible }) => {
            const featureFlags: EvaluatedFlags = { 'signals-report-checks-replace': legacyRollout }
            if (rollout !== undefined) {
                featureFlags['signals-report-monitoring'] = rollout
            }
            const tools = await getToolsFromContext(createMockContext(scopes), { featureFlags })
            expect(tools.some((tool) => tool.name === 'inbox-report-checks-replace')).toBe(visible)
        }
    )

    // The legacy fallback lets codegen accept `hog_flow:write` here, which would hide these tools from send-scoped keys.
    it.each([
        { scopes: ['transactional_email:write'], visible: true },
        { scopes: ['hog_flow:write'], visible: true },
        { scopes: ['transactional_email:read'], visible: false },
    ])('making a template transactional needs the send scope: $scopes', async ({ scopes, visible }) => {
        const tools = await getToolsFromContext(createMockContext(scopes), { featureFlags: {} })
        const names = tools.map((tool) => tool.name)

        for (const name of [
            'workflows-make-email-template-transactional-prepare',
            'workflows-make-email-template-transactional-execute',
        ]) {
            expect(names.includes(name)).toBe(visible)
        }
    })

    it.each([
        { scopes: ['billing:read'], visible: true },
        { scopes: [], visible: false },
    ])('billing read tools require a scope but no rollout flag: $visible', async ({ scopes, visible }) => {
        const tools = await getToolsFromContext(createMockContext(scopes), { featureFlags: {} })
        const names = tools.map((tool) => tool.name)

        for (const name of ['billing-overview-get', 'billing-usage-get', 'billing-spend-get']) {
            expect(names.includes(name)).toBe(visible)
        }
    })

    it('should return all tools when user has * scope', async () => {
        const context = createMockContext(['*'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('dashboard-create')
        expect(toolNames).toContain('create-feature-flag')
        expect(toolNames).toContain('insight-query')
        expect(toolNames.length).toBeGreaterThan(25)
    })

    it('should only return dashboard tools when user has dashboard scopes', async () => {
        const context = createMockContext(['dashboard:read', 'dashboard:write'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('dashboard-create')
        expect(toolNames).toContain('dashboard-get')
        expect(toolNames).toContain('dashboards-get-all')
        expect(toolNames).toContain('dashboard-reorder-tiles')
        expect(toolNames).toContain('dashboard-transfer-tile')

        expect(toolNames).not.toContain('create-feature-flag')
        expect(toolNames).not.toContain('organizations-list')
    })

    it('should include read tools when user has write scope', async () => {
        const context = createMockContext(['feature_flag:write'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('create-feature-flag')
        expect(toolNames).toContain('feature-flag-get-all')
        expect(toolNames).toContain('feature-flag-get-definition')

        expect(toolNames).not.toContain('dashboard-create')
    })

    it('should only return read tools when user has read scope', async () => {
        const context = createMockContext(['query:read'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        // insight-query is in the hand-written TOOL_MAP and requires query:read
        expect(toolNames).toContain('insight-query')
        expect(toolNames).toContain('execute-sql')

        expect(toolNames).not.toContain('dashboard-create')
    })

    it('should return multiple scope tools when user has multiple scopes', async () => {
        const context = createMockContext(['dashboard:read', 'feature_flag:write', 'organization:read'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('dashboard-get')
        expect(toolNames).toContain('create-feature-flag')
        expect(toolNames).toContain('organization-get')

        expect(toolNames).not.toContain('dashboard-create')
        expect(toolNames).not.toContain('insight-create')
    })

    it('should expose managed warehouse monitoring only with its read scope and feature flag', async () => {
        const managedWarehouseTools = ['managed-warehouse-monitoring-get', 'managed-warehouse-metric-history-get']
        const enabledOptions = { featureFlags: { 'data-warehouse-scene': true } }

        const authorizedTools = await getToolsFromContext(createMockContext(['warehouse_view:read']), enabledOptions)
        const wrongScopeTools = await getToolsFromContext(createMockContext(['query:read']), enabledOptions)
        const flagDisabledTools = await getToolsFromContext(createMockContext(['warehouse_view:read']), {
            featureFlags: { 'data-warehouse-scene': false },
        })
        const authorizedToolNames = authorizedTools.map((tool) => tool.name)
        const wrongScopeToolNames = wrongScopeTools.map((tool) => tool.name)
        const flagDisabledToolNames = flagDisabledTools.map((tool) => tool.name)

        for (const toolName of managedWarehouseTools) {
            expect(authorizedToolNames).toContain(toolName)
            expect(wrongScopeToolNames).not.toContain(toolName)
            expect(flagDisabledToolNames).not.toContain(toolName)
        }
    })

    it('should expose managed warehouse Trino monitoring only with its read scope and feature flag', async () => {
        const trinoTools = ['managed-warehouse-trino-monitoring-get', 'managed-warehouse-trino-metric-history-get']
        const enabledOptions = { featureFlags: { 'managed-warehouse-trino-query': true } }

        const authorizedTools = await getToolsFromContext(createMockContext(['warehouse_view:read']), enabledOptions)
        const wrongScopeTools = await getToolsFromContext(createMockContext(['query:read']), enabledOptions)
        const duckdbFlagOnlyTools = await getToolsFromContext(createMockContext(['warehouse_view:read']), {
            featureFlags: { 'data-warehouse-scene': true },
        })
        const authorizedToolNames = authorizedTools.map((tool) => tool.name)
        const wrongScopeToolNames = wrongScopeTools.map((tool) => tool.name)
        const duckdbFlagOnlyToolNames = duckdbFlagOnlyTools.map((tool) => tool.name)

        for (const toolName of trinoTools) {
            expect(authorizedToolNames).toContain(toolName)
            expect(wrongScopeToolNames).not.toContain(toolName)
            expect(duckdbFlagOnlyToolNames).not.toContain(toolName)
        }
    })

    it.each([
        ['notebooks-widget-generate', ['notebook:write', 'query:read']],
        ['notebooks-widget-status', ['notebook:read']],
        ['notebooks-widget-cancel', ['notebook:write']],
    ] satisfies [string, string[]][])(
        'exposes %s with the required scopes without feature flags',
        async (toolName, scopes) => {
            const context = createMockContext(scopes)
            const enabledOptions = { aiConsentGiven: true }
            const enabled = await getToolsFromContext(context, enabledOptions)
            expect(enabled.map((tool) => tool.name)).toContain(toolName)

            for (const missingScope of scopes) {
                const denied = await getToolsFromContext(
                    createMockContext(scopes.filter((scope) => scope !== missingScope)),
                    enabledOptions
                )
                expect(denied.map((tool) => tool.name)).not.toContain(toolName)
            }
        }
    )

    it('should return only tools with no required scopes when user has no matching scopes', async () => {
        const context = createMockContext(['some:unknown'])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        // Only tools with no required scopes (or that bypass scope checks) should be available.
        expect(toolNames).toContain('debug-mcp-ui-apps')
        expect(toolNames).toContain('agent-feedback')
        expectAllToolsHaveNoRequiredScopes(toolNames)
    })

    it('should return only tools with no required scopes when user has empty scopes', async () => {
        const context = createMockContext([])
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('debug-mcp-ui-apps')
        expect(toolNames).toContain('agent-feedback')
        expectAllToolsHaveNoRequiredScopes(toolNames)
    })
})

describe('Tool Filtering - Staff-only (OAuth-hidden scope) tools', () => {
    const STAFF_TOOLS = ['managed-migrations-support-list', 'managed-migrations-support-get']

    it.each([
        {
            description: 'hidden from a full-access `*` key even for a staff user',
            scopes: ['*'],
            getUser: async () => ({ is_staff: true }),
            visible: false,
        },
        {
            description: 'visible for a staff user whose key explicitly carries the hidden scope',
            scopes: ['batch_import_support:read', 'user:read'],
            getUser: async () => ({ is_staff: true }),
            visible: true,
        },
        {
            description: 'hidden from a non-staff user even when the key carries the hidden scope',
            scopes: ['batch_import_support:read', 'user:read'],
            getUser: async () => ({ is_staff: false }),
            visible: false,
        },
        {
            // Default mock getUser rejects, like a key minted without `user:read`.
            description: 'hidden (fail closed) when staffness cannot be determined',
            scopes: ['batch_import_support:read'],
            getUser: undefined,
            visible: false,
        },
        {
            // The staff endpoints reject tenant-scoped keys, so discovery must not
            // advertise tools whose every call would 403.
            description: 'hidden for a tenant-scoped key even with staff + explicit scope',
            scopes: ['batch_import_support:read', 'user:read'],
            getUser: async () => ({ is_staff: true }),
            apiKeyExtra: { scoped_organizations: ['0195b1a0-0000-0000-0000-000000000000'] },
            visible: false,
        },
    ])('$description', async ({ scopes, getUser, visible, apiKeyExtra }) => {
        const context = createMockContext(scopes, getUser, apiKeyExtra)
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)

        for (const tool of STAFF_TOOLS) {
            if (visible) {
                expect(toolNames).toContain(tool)
            } else {
                expect(toolNames).not.toContain(tool)
            }
        }
    })
})

/**
 * Asserts that every tool in `toolNames` has an empty `required_scopes` array
 * in its definition. Used by the "user has no scopes" tests so they don't
 * break when a new no-scope utility tool is added.
 */
function expectAllToolsHaveNoRequiredScopes(toolNames: string[]): void {
    const definitions = getToolDefinitions()
    for (const name of toolNames) {
        const def = definitions[name]
        if (def === undefined) {
            // Hand-written tools like `insight-query` aren't always present in
            // the static definitions; the scope filter handles them separately.
            continue
        }
        expect(def.required_scopes).toEqual([])
    }
}

describe('OAUTH_SCOPES_SUPPORTED completeness', () => {
    // Minted directly into a server-issued token, never advertised via OAuth metadata
    // (mirrors INTERNAL_API_SCOPE_OBJECTS in posthog/scopes/exposure.py). Tools may require them, but
    // they are intentionally absent from OAUTH_SCOPES_SUPPORTED, so exclude them here.
    const SERVER_MINT_ONLY_SCOPES = new Set([
        'context_layer_internal:write',
        'hog_flow_proposal:write',
        'internal_run:read',
        'signal_scout_internal:read',
        'signal_scout_internal:write',
        'signal_scout_monitoring:write',
        'signal_scout_report:read',
        'signal_scout_report:write',
        'signal_scratchpad_internal:read',
        'signal_scratchpad_internal:write',
    ])

    // OAuth-hidden scopes (generated from OAUTH_HIDDEN_SCOPE_OBJECTS in posthog/scopes/exposure.py)
    // are PAT-grantable but never OAuth-advertised: tools requiring one (e.g. the staff-only
    // managed-migrations support tools) only surface for personal API keys carrying it.
    const oauthHiddenScopes = new Set<string>(OAUTH_SCOPES_HIDDEN)

    it('should include every scope referenced in tool definitions', () => {
        const supportedScopes = new Set<string>(OAUTH_SCOPES_SUPPORTED)

        const allDefinitions = getToolDefinitions()

        const scopesFromTools = new Set<string>()
        for (const def of Object.values(allDefinitions)) {
            for (const scope of def.required_scopes) {
                scopesFromTools.add(scope)
            }
        }

        const missing = [...scopesFromTools]
            .filter((s) => !supportedScopes.has(s) && !SERVER_MINT_ONLY_SCOPES.has(s) && !oauthHiddenScopes.has(s))
            .sort()

        expect(
            missing,
            `OAUTH_SCOPES_SUPPORTED is missing scopes used by tool definitions: ${missing.join(', ')}`
        ).toEqual([])
    })
})

describe('server-minted scope matching', () => {
    it('requires literal internal scopes instead of accepting a wildcard', () => {
        expect(hasScope(['*'], 'context_layer_internal:write')).toBe(false)
        expect(hasScope(['context_layer_internal:write'], 'context_layer_internal:write')).toBe(true)
    })

    // The scratchpad write scope was split out of `signal_scout_internal`, which is on the
    // server-mint-only list. Moving the tools without moving the object would let a
    // user-consented `*` token through this filter and back onto durable agent memory, which
    // later runs read verbatim into their prompts.
    it('never lets a wildcard reach the scratchpad write scope', () => {
        expect(hasScope(['*'], 'signal_scratchpad_internal:write')).toBe(false)
        expect(hasScope(['signal_scratchpad_internal:write'], 'signal_scratchpad_internal:write')).toBe(true)
    })

    // Withholding the wildcard from these objects must not also withhold write-implies-read.
    // Scout sandbox tokens carry `signal_scout_internal:write` and never the `:read` form, so
    // dropping that rule hid `scout-members-list` from every scout's toolset and left reports
    // with nobody to route to. Django authorizes the same tokens with the rule applied.
    it.each([
        'context_layer_internal',
        'internal_run',
        'mcp_builtin_agent',
        'signal_scout_internal',
        'signal_scout_report',
        'signal_scratchpad_internal',
    ])('lets a %s:write token satisfy the matching :read scope', (scopeObject) => {
        expect(hasScope([`${scopeObject}:write`], `${scopeObject}:read`)).toBe(true)
        // The implication runs one way only.
        expect(hasScope([`${scopeObject}:read`], `${scopeObject}:write`)).toBe(false)
        // A wildcard still reaches neither form.
        expect(hasScope(['*'], `${scopeObject}:read`)).toBe(false)
        expect(hasScope(['*'], `${scopeObject}:write`)).toBe(false)
    })

    it('does not let a write on one internal object reach another', () => {
        expect(hasScope(['signal_scout_report:write'], 'signal_scout_internal:read')).toBe(false)
    })

    // Keys and tokens issued before the inbox got its own scope carry only `task:*`.
    it.each([
        { held: ['task:read'], required: 'inbox:read', allowed: true },
        { held: ['task:write'], required: 'inbox:read', allowed: true },
        { held: ['task:write'], required: 'inbox:write', allowed: true },
        { held: ['task:read'], required: 'inbox:write', allowed: false },
        { held: ['inbox:read'], required: 'inbox:read', allowed: true },
        { held: ['task:write'], required: 'insight:read', allowed: false },
    ])('lets a legacy task scope satisfy an inbox scope: $held -> $required', ({ held, required, allowed }) => {
        expect(hasScope(held, required)).toBe(allowed)
    })

    it('leaves wildcard and write-implies-read intact for user-grantable scopes', () => {
        expect(hasScope(['*'], 'insight:read')).toBe(true)
        expect(hasScope(['*'], 'insight:write')).toBe(true)
        expect(hasScope(['insight:write'], 'insight:read')).toBe(true)
        expect(hasScope(['insight:read'], 'insight:write')).toBe(false)
    })
})

describe('getAdvertisedOAuthScopes', () => {
    const supported = new Set<string>(OAUTH_SCOPES_SUPPORTED)
    const advertised = getAdvertisedOAuthScopes()
    const advertisedSet = new Set(advertised)

    it('stays a subset of OAUTH_SCOPES_SUPPORTED so nothing is rejected at /authorize', () => {
        const outside = advertised.filter((s) => !supported.has(s))
        expect(outside, `advertised scopes not grantable by the AS: ${outside.join(', ')}`).toEqual([])
    })

    it('keeps the identity scopes that ride every authorize', () => {
        for (const scope of OAUTH_SCOPES_SUPPORTED.filter((s) => !s.includes(':'))) {
            expect(advertisedSet.has(scope), `missing identity scope: ${scope}`).toBe(true)
        }
    })

    it('covers every grantable scope the tool catalog requires', () => {
        const required = new Set<string>()
        for (const def of Object.values(getToolDefinitions())) {
            for (const scope of def.required_scopes) {
                required.add(scope)
            }
        }
        const missing = [...required].filter((s) => supported.has(s) && !advertisedSet.has(s)).sort()
        expect(missing, `tool-required scopes dropped from the advertised list: ${missing.join(', ')}`).toEqual([])
    })

    it('narrows the full grantable set rather than mirroring it', () => {
        expect(advertised.length).toBeLessThan(OAUTH_SCOPES_SUPPORTED.length)
    })
})

describe('Tool Filtering - excludeTools', () => {
    const excludeTests = [
        {
            excludeTools: ['switch-organization', 'switch-project'],
            description: 'excludes both switch tools when project ID is provided',
            expectedExcluded: ['switch-organization', 'switch-project'],
            expectedIncluded: ['organizations-list', 'projects-get'],
        },
        {
            excludeTools: ['switch-organization'],
            description: 'excludes only switch-organization when org ID is provided',
            expectedExcluded: ['switch-organization'],
            expectedIncluded: ['switch-project', 'organizations-list', 'projects-get'],
        },
        {
            excludeTools: [],
            description: 'excludes nothing when empty array',
            expectedExcluded: [],
            expectedIncluded: ['switch-organization', 'switch-project'],
        },
        {
            excludeTools: undefined,
            description: 'excludes nothing when undefined',
            expectedExcluded: [],
            expectedIncluded: ['switch-organization', 'switch-project'],
        },
    ]

    it.each(excludeTests)('should $description', async ({ excludeTools, expectedExcluded, expectedIncluded }) => {
        const context = createMockContext(['*'])
        const tools = await getToolsFromContext(context, { excludeTools })
        const toolNames = tools.map((t) => t.name)

        for (const tool of expectedExcluded) {
            expect(toolNames).not.toContain(tool)
        }
        for (const tool of expectedIncluded) {
            expect(toolNames).toContain(tool)
        }
    })

    it('should combine excludeTools with feature filtering', async () => {
        const context = createMockContext(['*'])
        const tools = await getToolsFromContext(context, {
            features: ['workspace'],
            excludeTools: ['switch-organization', 'switch-project'],
        })
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).toContain('projects-get')
        expect(toolNames).not.toContain('switch-organization')
        expect(toolNames).not.toContain('switch-project')
        expect(toolNames).not.toContain('dashboard-create')
    })
})

describe('Tool Filtering - AI Consent', () => {
    it.each([true, false, undefined])(
        'requires consent to start conversion recommendations but keeps saved results readable (%s)',
        (aiConsentGiven) => {
            const tools = getToolsForFeatures({
                aiConsentGiven,
                featureFlags: { 'marketing-analytics-conversion-setup-ai': true },
            })
            expect(tools).toContain('marketing-analytics-conversion-recommendations')
            expect(tools.includes('marketing-analytics-start-conversion-recommendations')).toBe(aiConsentGiven === true)
        }
    )

    it('should exclude tools requiring AI consent when aiConsentGiven is false', () => {
        const tools = getToolsForFeatures({ aiConsentGiven: false })
        expect(tools).not.toContain('llma-summarization-create')
    })

    it('should include tools requiring AI consent when aiConsentGiven is true', () => {
        const tools = getToolsForFeatures({ aiConsentGiven: true })
        expect(tools).toContain('llma-summarization-create')
    })

    it('should exclude tools requiring AI consent when aiConsentGiven is undefined', () => {
        const tools = getToolsForFeatures({ aiConsentGiven: undefined })
        expect(tools).not.toContain('llma-summarization-create')
    })

    it('should not exclude tools that do not require AI consent when aiConsentGiven is false', () => {
        const tools = getToolsForFeatures({ aiConsentGiven: false })
        expect(tools).toContain('dashboard-get')
        expect(tools).toContain('feature-flag-get-all')
    })

    it('should combine aiConsentGiven with feature filtering', () => {
        const tools = getToolsForFeatures({ features: ['llm_analytics'], aiConsentGiven: false })
        expect(tools).not.toContain('llma-summarization-create')
        expect(tools).toContain('get-llm-total-costs-for-project')
    })

    it('should filter AI consent tools via getToolsFromContext when org denies consent', async () => {
        const context: Context = {
            api: {} as any,
            cache: {} as any,
            env: {
                MCP_APPS_BASE_URL: undefined,
                POSTHOG_ANALYTICS_API_KEY: undefined,
                POSTHOG_ANALYTICS_HOST: undefined,
                POSTHOG_API_BASE_URL: undefined,
                POSTHOG_PUBLIC_URL: undefined,
                POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: undefined,
                POSTHOG_UI_APPS_TOKEN: undefined,
            },
            stateManager: {
                getApiKey: async () => ({ scopes: ['*'] }),
                getAiConsentGiven: async () => false,
            } as any,
            sessionManager: new SessionManager({} as any),
            getDistinctId: async () => 'test-distinct-id',
            trackEvent: async () => {},
        }
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)
        expect(toolNames).not.toContain('llma-summarization-create')
        expect(toolNames).toContain('dashboard-get')
    })

    it('should include AI consent tools via getToolsFromContext when org approves consent', async () => {
        const context: Context = {
            api: {} as any,
            cache: {} as any,
            env: {
                MCP_APPS_BASE_URL: undefined,
                POSTHOG_ANALYTICS_API_KEY: undefined,
                POSTHOG_ANALYTICS_HOST: undefined,
                POSTHOG_API_BASE_URL: undefined,
                POSTHOG_PUBLIC_URL: undefined,
                POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: undefined,
                POSTHOG_UI_APPS_TOKEN: undefined,
            },
            stateManager: {
                getApiKey: async () => ({ scopes: ['*'] }),
                getAiConsentGiven: async () => true,
            } as any,
            sessionManager: new SessionManager({} as any),
            getDistinctId: async () => 'test-distinct-id',
            trackEvent: async () => {},
        }
        const tools = await getToolsFromContext(context)
        const toolNames = tools.map((t) => t.name)
        expect(toolNames).toContain('llma-summarization-create')
    })
})

describe('Tool Filtering - Scoped Teams', () => {
    // Tools whose `required_scopes` include an `organization:*` (or
    // `organization_member:*`, etc.) scope can't be exercised with a
    // project-scoped key — the backend 403s them. Hide from `tools/list` for
    // sessions whose token carries `scoped_teams`, surface them otherwise.
    it('hides tools the backend refuses for a project-scoped token when scopedTeams is non-empty', () => {
        const tools = getToolsForFeatures({
            scopedTeams: [42],
            featureFlags: { 'organization-billing-api': true, 'cross-project-dashboards': true },
        })
        expect(tools).not.toContain('roles-list') // organization:read
        expect(tools).not.toContain('org-members-list') // organization_member:read
        expect(tools).not.toContain('organizations-list') // organization:read
        expect(tools).not.toContain('organization-get') // organization:read
        expect(tools).not.toContain('projects-get') // organization:read
        expect(tools).not.toContain('billing-usage-timeseries-get') // organization route, billing:read
        expect(tools).not.toContain('cross-project-dashboards-list') // organization route, cross_project_dashboard:read
    })

    it('keeps project-scoped tools visible when scopedTeams is non-empty', () => {
        const tools = getToolsForFeatures({
            scopedTeams: [42],
            featureFlags: { 'context-layer': true, 'organization-billing-api': true },
        })
        expect(tools).toContain('dashboard-get')
        expect(tools).toContain('feature-flag-get-all')
        expect(tools).toContain('billing-project-usage-timeseries-get')
        expect(tools).toContain('project-get') // under the organization, but the URL names the project
        expect(tools).not.toContain('context-wiki-channel-resolve')
        expect(tools).not.toContain('context-wiki-page-retrieve')
        expect(tools).not.toContain('context-wiki-page-update')
        expect(tools).toContain('task-context-wiki-channel-resolve')
        expect(tools).toContain('task-context-wiki-page-retrieve')
        expect(tools).toContain('task-context-wiki-page-update')
    })

    it('keeps org-scope tools visible when scopedTeams is empty (unscoped token)', () => {
        const tools = getToolsForFeatures({
            scopedTeams: [],
            featureFlags: { 'context-layer': true, 'organization-billing-api': true },
        })
        expect(tools).toContain('roles-list')
        expect(tools).toContain('organization-get')
        expect(tools).toContain('context-wiki-page-update')
        expect(tools).toContain('billing-usage-timeseries-get')
    })

    it('keeps org-scope tools visible when scopedTeams is undefined', () => {
        const tools = getToolsForFeatures({ scopedTeams: undefined })
        expect(tools).toContain('roles-list')
        expect(tools).toContain('organization-get')
    })

    it('combines scopedTeams with feature filtering', () => {
        const tools = getToolsForFeatures({ features: ['workspace'], scopedTeams: [42] })
        expect(tools).not.toContain('organizations-list')
        expect(tools).not.toContain('organization-get')
    })
})

describe('Tool Filtering - Read-Only Mode', () => {
    it('should only return read-only tools when readOnly is true', () => {
        const tools = getToolsForFeatures({ readOnly: true })
        const definitions = getToolDefinitions()

        for (const toolName of tools) {
            const def = definitions[toolName] as ToolDefinition
            expect(def.annotations.readOnlyHint, `${toolName} should be readOnly`).toBe(true)
        }

        expect(tools).toContain('dashboard-get')
        expect(tools).toContain('dashboards-get-all')
        expect(tools).toContain('insights-list')
        expect(tools).not.toContain('dashboard-create')
        expect(tools).not.toContain('dashboard-delete')
        expect(tools).not.toContain('insight-create')
    })

    it('should return all tools when readOnly is false', () => {
        const allTools = getToolsForFeatures({})
        const readOnlyFalseTools = getToolsForFeatures({ readOnly: false })

        expect(readOnlyFalseTools).toEqual(allTools)
    })

    it('should return all tools when readOnly is undefined', () => {
        const allTools = getToolsForFeatures({})
        const readOnlyUndefinedTools = getToolsForFeatures({ readOnly: undefined })

        expect(readOnlyUndefinedTools).toEqual(allTools)
    })

    it('should combine readOnly with feature filtering', () => {
        const tools = getToolsForFeatures({ features: ['dashboards'], readOnly: true })

        expect(tools).toContain('dashboard-get')
        expect(tools).toContain('dashboards-get-all')
        expect(tools).not.toContain('dashboard-create')
        expect(tools).not.toContain('dashboard-delete')
        expect(tools).not.toContain('dashboard-update')
        expect(tools).not.toContain('feature-flag-get-all')
    })

    it('should combine readOnly with excludeTools via getToolsFromContext', async () => {
        const context = createMockContext(['*'])
        const tools = await getToolsFromContext(context, {
            readOnly: true,
            excludeTools: ['dashboard-get'],
        })
        const toolNames = tools.map((t) => t.name)

        expect(toolNames).not.toContain('dashboard-get')
        expect(toolNames).not.toContain('dashboard-create')
        expect(toolNames).toContain('dashboards-get-all')
    })
})

describe('Tool Filtering - Feature Flags', () => {
    it.each([undefined, false, true])('gates rubric and private trial tools on scout-trials: %s', (enabled) => {
        const tools = getToolsForFeatures({ featureFlags: { 'scout-trials': enabled } })
        expect(tools).toContain('scout-runs-list')
        for (const name of [
            'scout-rubric-generate',
            'scout-rubric-get',
            'scout-rubric-save',
            'scout-trial-create',
            'scout-trial-get',
            'scout-trial-setup',
            'scout-trial-start',
            'scout-trial-report',
            'scout-trial-resume',
            'scout-trial-list',
            'scout-trial-archive',
        ]) {
            expect(tools.includes(name), name).toBe(enabled === true)
        }
    })

    const baseAnnotations = {
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
        readOnlyHint: true,
    }

    const baseDef: ToolDefinition = {
        description: 'test',
        category: 'Test',
        feature: 'test',
        summary: 'test',
        title: 'test',
        required_scopes: ['test:read'],
        annotations: baseAnnotations,
    }

    // We test the feature flag filtering logic by importing getToolsForFeatures
    // which internally calls getToolDefinitions. Since we can't easily mock the
    // module import in this ESM environment, we instead test the filtering logic
    // by adding feature-flagged entries into the real definitions. We use
    // getToolDefinitions() to get the real definitions, extend them with
    // feature-flagged tools, and then call the filter function with a wrapper.
    //
    // However, getToolsForFeatures calls getToolDefinitions internally, so we
    // need a different approach: directly test the filtering logic extracted
    // as a pure function.

    it('should not affect tools without feature_flag when featureFlags is provided', () => {
        const withoutFlags = getToolsForFeatures({})
        const withFlags = getToolsForFeatures({ featureFlags: { 'some-flag': true } })
        expect(withFlags).toEqual(withoutFlags)
    })

    it('should not affect tools without feature_flag when featureFlags is empty', () => {
        const withoutFlags = getToolsForFeatures({})
        const withFlags = getToolsForFeatures({ featureFlags: {} })
        expect(withFlags).toEqual(withoutFlags)
    })

    it('notebooks-collaboration flag retires the legacy PATCH tool', () => {
        const off = getToolsForFeatures({ featureFlags: { 'notebooks-collaboration': false } })
        expect(off).toContain('notebooks-partial-update')
        expect(off).not.toContain('notebook-edit')

        const on = getToolsForFeatures({ featureFlags: { 'notebooks-collaboration': true } })
        expect(on).toContain('notebooks-update-cell')
        expect(on).not.toContain('notebooks-partial-update')
    })

    it.each([false, true])('app tools require their own flag with collaboration=%s', async (collaboration) => {
        for (const enabled of [false, true]) {
            const tools = await getToolsFromContext(createMockContext(['notebook:read', 'notebook:write']), {
                featureFlags: { 'notebooks-collaboration': collaboration, 'notebook-app-builder': enabled },
            })
            const names = tools.map((tool) => tool.name)
            expect(names.includes('notebooks-app-get')).toBe(enabled)
            expect(names.includes('notebooks-app-update')).toBe(enabled)
        }
    })

    it('organization-billing-api flag gates the tools that call the organization and project billing routes', () => {
        const gated = [
            'billing-subscription-get',
            'billing-usage-status-get',
            'billing-usage-timeseries-get',
            'billing-spend-timeseries-get',
            'billing-projects-list',
            'billing-project-usage-summary-get',
            'billing-project-usage-timeseries-get',
            'billing-project-spend-timeseries-get',
            'billing-project-features-get',
            'billing-project-products-summary-get',
            'billing-project-usage-status-get',
        ]
        const off = getToolsForFeatures({ featureFlags: { 'organization-billing-api': false } })
        for (const tool of gated) {
            expect(off).not.toContain(tool)
        }

        const on = getToolsForFeatures({ featureFlags: { 'organization-billing-api': true } })
        for (const tool of gated) {
            expect(on).toContain(tool)
        }
    })

    it('customer-analytics-csp flag gates account meeting tools', () => {
        const off = getToolsForFeatures({ featureFlags: { 'customer-analytics-csp': false } })
        expect(off).not.toContain('accounts-meetings-list')

        const on = getToolsForFeatures({ featureFlags: { 'customer-analytics-csp': true } })
        expect(on).toContain('accounts-meetings-list')
    })

    it('lists workflow disable without a rollout flag', () => {
        expect(getToolsForFeatures({ features: ['workflows'] })).toContain('workflows-disable')
    })

    it('exposes only the current notebook tools without rollout flags', () => {
        const tools = getToolsForFeatures({ featureFlags: {} })
        expect(tools).toContain('notebooks-create-markdown')
        expect(tools).toContain('notebooks-add-cell')
        expect(tools).toContain('notebooks-update-cell')
        expect(tools).toContain('notebooks-delete-cell')
        expect(tools).toContain('notebooks-set-variables')
        expect(tools).toContain('notebooks-run')
        expect(tools).toContain('notebooks-run-status')
        expect(tools).toContain('notebooks-run-cell')
        expect(tools).toContain('notebooks-run-cell-result')
        expect(tools).toContain('notebooks-get')
        expect(tools).toContain('notebooks-list-frames')
        expect(tools).toContain('notebooks-configure-compute')
        expect(tools).not.toContain('notebooks-create')
        expect(tools).not.toContain('notebooks-retrieve')

        expect(tools).not.toContain('notebook-edit')
    })

    it('getRequiredFeatureFlags should return flags used by current definitions', () => {
        const allFlags = getRequiredFeatureFlags()
        const branchFlags = [
            'notebook-app-builder',
            'workflows-email-activity',
            'scout-trials',
            'scout-scratchpad-discard-mcp',
            'scout-config-retrieve-mcp',
            'signals-report-monitoring',
            'inbox-report-actions-mcp',
            'signals-reviewer-exclusions-mcp',
            'cross-project-dashboards',
            'warehouse-suggestions',
            'scouts-tool-access',
            'replay-vision-scanner-dashboard',
            'metrics-dashboard-import',
            'managed-warehouse-trino-query',
            'workflows-destination-suggestion',
            'marketing-analytics-conversion-setup-ai',
            'insight-data-checks',
            'activity-summary',
            'personal-inbox-ranking',
            'inbox-reports-search',
            'anomalies-search',
            'feature-flag-rules-v2-mcp',
            'investigate-insight',
            'mcp-session-recording-console-logs',
            'discussions-slack-sync',
            'ui-customization',
            'warehouse-migration-import',
            'mcp-feature-flag-restore-version',
            'platform-alerts-source-warehouse',
            'platform-alerts-source-error-tracking',
            'dwh-custom-source-ai-builder',
            'data-warehouse-rename-saved-view',
            'signals-source-filters',
            'error-tracking-issue-tags',
            'inbox-plan-edits-mcp',
            'scout-send-message',
            'inbox-slack-channel-scouts',
            'feature-flag-delete-in-projects',
        ]
        expect(allFlags).toEqual(expect.arrayContaining(branchFlags))
        // The flags branches add are asserted on the line above and held out of the list and
        // count below. Those belong to master and move with every flag master adds or drops, so a
        // stacked branch that adds one does not edit them.
        const flags = allFlags.filter((flag) => !branchFlags.includes(flag))
        expect(flags).toEqual(
            expect.arrayContaining([
                'logs-anomalies',
                'llm-analytics-datasets',
                'tracing',
                'visual-review',
                'customer-analytics-csp',
                'customer-analytics-feature-requests',
                'customer-analytics-customer-tasks',
                'notebooks-collaboration',
                'tasks',
                'tasks-mcp-agent-run-start',
                'marketing-analytics-mcp',
                'field-notes',
                'mcp-analytics-intent-routing',
                'engineering-analytics',
                'web-analytics-path-cleaning-suggestions',
                'stamphog',
                'review-hog',
                'warehouse-person-properties',
                'organization-billing-api',
                'streamlit-apps',
                'posthog-connect',
                'experiment-behavior-comparison',
                'experiment-setup-context',
                'data-warehouse-scene',
                'context-layer',
                'warehouse-multi-destination',
                'autoresearch',
                'subscription-source-summaries',
                'web-analytics-content-autopilot',
                'self-driving-usage-display',
                'logs-agent-tools',
                'release-objects',
                'signals-monitor-pr',
                'today-custom-places',
            ])
        )
        expect(flags).toContain('ai-observability-composite-validation')
        expect(allFlags).not.toContain('dashboard-widgets')
        expect(allFlags).not.toContain('self-driving-usage-mcp')
        expect(flags).toHaveLength(37)
    })

    it('keeps human and task context wiki tools on separate scopes', () => {
        const definitions = getToolDefinitions()
        expect(definitions['context-wiki-page-update']!.required_scopes).toEqual(['organization:write'])
        expect(definitions['task-context-wiki-page-update']!.required_scopes).toEqual([
            'task:write',
            'internal_run:read',
            'context_layer_internal:write',
        ])
    })

    it('shows task context writes only to write-enabled task credentials', async () => {
        const options = { featureFlags: { 'context-layer': true } }
        const readOnlyTools = await getToolsFromContext(
            createMockContext(['task:read', 'task:write', 'internal_run:read']),
            options
        )
        const writeTools = await getToolsFromContext(
            createMockContext(['task:read', 'task:write', 'internal_run:read', 'context_layer_internal:write']),
            options
        )

        expect(readOnlyTools.map((tool) => tool.name)).toContain('task-context-wiki-page-retrieve')
        expect(readOnlyTools.map((tool) => tool.name)).not.toContain('task-context-wiki-page-update')
        expect(writeTools.map((tool) => tool.name)).toContain('task-context-wiki-page-update')
    })

    // Exercise the real predicate (toolPassesFlagGate) over hand-rolled entries
    // so we can cover variant / behavior / missing-flag matrices without
    // having to register fake tools into the global tool registry.
    describe('feature flag filter predicate', () => {
        function filterByFeatureFlags(entries: [string, ToolDefinition][], featureFlags?: EvaluatedFlags): string[] {
            return entries.filter(([_, def]) => toolPassesFlagGate(def, featureFlags)).map(([name]) => name)
        }

        it('should include tools with feature_flag when flag is enabled', () => {
            const entries: [string, ToolDefinition][] = [
                ['tool-a', { ...baseDef }],
                ['tool-b', { ...baseDef, feature_flag: 'flag-new-tool' }],
            ]
            const tools = filterByFeatureFlags(entries, { 'flag-new-tool': true })
            expect(tools).toContain('tool-a')
            expect(tools).toContain('tool-b')
        })

        it('should exclude tools with feature_flag when flag is disabled', () => {
            const entries: [string, ToolDefinition][] = [
                ['tool-a', { ...baseDef }],
                ['tool-b', { ...baseDef, feature_flag: 'flag-new-tool' }],
            ]
            const tools = filterByFeatureFlags(entries, { 'flag-new-tool': false })
            expect(tools).toContain('tool-a')
            expect(tools).not.toContain('tool-b')
        })

        it('should exclude enable-gated tools when no featureFlags provided', () => {
            const entries: [string, ToolDefinition][] = [
                ['tool-a', { ...baseDef }],
                ['tool-b', { ...baseDef, feature_flag: 'flag-new-tool' }],
            ]
            const tools = filterByFeatureFlags(entries)
            expect(tools).toContain('tool-a')
            expect(tools).not.toContain('tool-b')
        })

        it('should exclude enable-gated tools when flag is missing from evaluated map', () => {
            const entries: [string, ToolDefinition][] = [
                ['tool-a', { ...baseDef }],
                ['tool-b', { ...baseDef, feature_flag: 'flag-new-tool' }],
            ]
            const tools = filterByFeatureFlags(entries, {})
            expect(tools).toContain('tool-a')
            expect(tools).not.toContain('tool-b')
        })

        it('should hide tool with disable behavior when flag is enabled', () => {
            const entries: [string, ToolDefinition][] = [
                ['old-tool', { ...baseDef, feature_flag: 'flag-sunset', feature_flag_behavior: 'disable' }],
                ['new-tool', { ...baseDef, feature_flag: 'flag-sunset' }],
            ]
            const tools = filterByFeatureFlags(entries, { 'flag-sunset': true })
            expect(tools).not.toContain('old-tool')
            expect(tools).toContain('new-tool')
        })

        it('should show tool with disable behavior when flag is off', () => {
            const entries: [string, ToolDefinition][] = [
                ['old-tool', { ...baseDef, feature_flag: 'flag-sunset', feature_flag_behavior: 'disable' }],
                ['new-tool', { ...baseDef, feature_flag: 'flag-sunset' }],
            ]
            const tools = filterByFeatureFlags(entries, { 'flag-sunset': false })
            expect(tools).toContain('old-tool')
            expect(tools).not.toContain('new-tool')
        })

        it('should include disable-gated tools when no featureFlags provided', () => {
            const entries: [string, ToolDefinition][] = [
                ['old-tool', { ...baseDef, feature_flag: 'flag-sunset', feature_flag_behavior: 'disable' }],
            ]
            const tools = filterByFeatureFlags(entries)
            expect(tools).toContain('old-tool')
        })

        it('should support same flag enabling new tools and disabling old ones', () => {
            const entries: [string, ToolDefinition][] = [
                ['old-tool-v1', { ...baseDef, feature_flag: 'flag-experiment', feature_flag_behavior: 'disable' }],
                ['new-tool-v2', { ...baseDef, feature_flag: 'flag-experiment' }],
                ['unrelated-tool', { ...baseDef }],
            ]

            // Flag on: new tool visible, old tool hidden
            const toolsOn = filterByFeatureFlags(entries, { 'flag-experiment': true })
            expect(toolsOn).toContain('new-tool-v2')
            expect(toolsOn).not.toContain('old-tool-v1')
            expect(toolsOn).toContain('unrelated-tool')

            // Flag off: old tool visible, new tool hidden
            const toolsOff = filterByFeatureFlags(entries, { 'flag-experiment': false })
            expect(toolsOff).not.toContain('new-tool-v2')
            expect(toolsOff).toContain('old-tool-v1')
            expect(toolsOff).toContain('unrelated-tool')
        })
    })
})

describe('getFlagGatedTools', () => {
    it('reports a retired tool with the successor its definition declares', () => {
        const gated = getFlagGatedTools({ featureFlags: { 'notebooks-collaboration': true } })

        expect(gated.find((tool) => tool.name === 'notebooks-partial-update')?.supersededBy).toEqual([
            'notebooks-update-cell',
            'notebooks-add-cell',
        ])
    })

    it('leaves out a tool the flags keep in the catalog', () => {
        const gated = getFlagGatedTools({ featureFlags: { 'notebooks-collaboration': false } })

        expect(gated.map((tool) => tool.name)).not.toContain('notebooks-partial-update')
    })

    it('reports a tool an unset flag never enabled, so a caller learns it exists', () => {
        const gated = getFlagGatedTools({ featureFlags: {} })

        const entry = gated.find((tool) => tool.name === 'accounts-meetings-list')
        expect(entry).not.toBeUndefined()
        expect(entry?.supersededBy).toEqual([])
    })

    // The successor lives on the definition next to the gate that retires the tool.
    // Without it, a call to the retired name reads to an agent as a removed capability.
    it('every retired tool declares a successor or says why it has none', () => {
        const undeclared = Object.entries(getToolDefinitions())
            .filter(([_, def]) => def.feature_flag_behavior === 'disable' || def.hidden_when_flag_on)
            .filter(([_, def]) => !def.superseded_by?.length && !def.redirect_hint)
            .map(([name]) => name)

        expect(undeclared).toEqual([])
    })
})

describe('toolPassesEntitlementGate', () => {
    const gated = { feature_entitlement: 'audit_logs' } as ToolDefinition
    const ungated = {} as ToolDefinition

    it('passes tools with no feature_entitlement regardless of features', () => {
        expect(toolPassesEntitlementGate(ungated, [], true)).toBe(true)
        expect(toolPassesEntitlementGate(ungated, undefined, true)).toBe(true)
    })

    it('passes when the org has the entitlement on cloud', () => {
        expect(toolPassesEntitlementGate(gated, ['audit_logs', 'sso'], true)).toBe(true)
    })

    it('hides when cloud org positively lacks the entitlement', () => {
        expect(toolPassesEntitlementGate(gated, ['sso'], true)).toBe(false)
        expect(toolPassesEntitlementGate(gated, [], true)).toBe(false)
    })

    it('fails open on self-hosted (isCloud false)', () => {
        expect(toolPassesEntitlementGate(gated, [], false)).toBe(true)
    })

    it('fails open when entitlements are unknown', () => {
        expect(toolPassesEntitlementGate(gated, undefined, true)).toBe(true)
    })
})

describe('Tool Filtering - Entitlements (activity log family)', () => {
    // Guards the full YAML -> generated definitions -> getToolsForFeatures wire-up:
    // a predicate-only test wouldn't catch the entitlement missing from the
    // generated JSON for these specific tools.
    it('hides audit-log tools for a cloud org without audit_logs, shows them with it', () => {
        const withoutAudit = getToolsForFeatures({ availableFeatures: [], isCloud: true })
        expect(withoutAudit).not.toContain('advanced-activity-logs-list')
        expect(withoutAudit).not.toContain('advanced-activity-logs-filters')

        const withAudit = getToolsForFeatures({ availableFeatures: ['audit_logs'], isCloud: true })
        expect(withAudit).toContain('advanced-activity-logs-list')
        expect(withAudit).toContain('advanced-activity-logs-filters')

        // Fail-open: unresolved entitlements still advertise.
        const unknown = getToolsForFeatures({ isCloud: true })
        expect(unknown).toContain('advanced-activity-logs-list')
    })
})

describe('Tool Filtering - Entitlements (access control family)', () => {
    const memberAndDefaultTools = [
        'access-control-defaults-get',
        'access-control-members-list',
        'access-control-member-objects-list',
        'access-control-member-properties-list',
        'access-control-default-objects-list',
        'access-control-default-properties-list',
    ]
    const roleTools = [
        'access-control-roles-list',
        'access-control-role-objects-list',
        'access-control-role-properties-list',
    ]

    it.each(memberAndDefaultTools)('%s needs access_control', (tool) => {
        expect(getToolsForFeatures({ availableFeatures: [], isCloud: true })).not.toContain(tool)
        expect(getToolsForFeatures({ availableFeatures: ['access_control'], isCloud: true })).toContain(tool)
    })

    it.each(roleTools)('%s needs role_based_access, not just access_control', (tool) => {
        expect(getToolsForFeatures({ availableFeatures: ['access_control'], isCloud: true })).not.toContain(tool)
        expect(getToolsForFeatures({ availableFeatures: ['role_based_access'], isCloud: true })).toContain(tool)
    })

    it('fails open when entitlements are unknown', () => {
        const unknown = getToolsForFeatures({ isCloud: true })
        for (const tool of [...memberAndDefaultTools, ...roleTools]) {
            expect(unknown).toContain(tool)
        }
    })
})

describe('Tool Filtering - Combined query tools', () => {
    const queryTool = (feature: string, gates: Partial<ToolDefinition> = {}): ToolDefinition => ({
        description: 'Run a query',
        category: 'Query wrappers',
        feature,
        summary: 'Query',
        title: 'Query',
        required_scopes: ['query:read'],
        annotations: { destructiveHint: false, idempotentHint: true, openWorldHint: true, readOnlyHint: true },
        ...gates,
    })
    const definitions: ToolDefinitions = {
        'test-trends': queryTool('product_analytics', { hidden_when_flag_on: 'test-one-tool' }),
        'test-web-overview': queryTool('web_analytics', { hidden_when_flag_on: 'test-one-tool' }),
        'test-analytics': queryTool('test_query_bundle', {
            feature_flag: 'test-one-tool',
            combines: ['test-trends', 'test-web-overview'],
            required_scopes: ['query:read', 'web_analytics:read'],
        }),
    }
    const featureFlags = { 'test-one-tool': true }
    const allowing = (filter: 'tools' | 'features' | 'heldTools', toolNames: string[]): Record<string, unknown> => {
        switch (filter) {
            case 'tools':
                return { tools: toolNames }
            case 'features':
                return { features: toolNames.map((name) => definitions[name]!.feature) }
            case 'heldTools':
                return { heldTools: getHeldTools(toolNames, definitions) }
        }
    }
    const roster = (options: Record<string, unknown>): string[] =>
        getToolsForFeatures({ definitions, featureFlags, ...options })

    it.each([
        ['tools', ['test-trends', 'test-web-overview'], true],
        ['tools', ['test-trends'], false],
        ['features', ['test-trends', 'test-web-overview'], true],
        ['features', ['test-trends'], false],
        ['heldTools', ['test-trends', 'test-web-overview'], true],
        ['heldTools', ['test-trends'], false],
    ] as const)('a %s filter allowing %j admits the combined tool: %s', (filter, toolNames, admitted) => {
        expect(roster(allowing(filter, [...toolNames])).includes('test-analytics')).toBe(admitted)
    })

    it.each(['tools', 'features', 'heldTools'] as const)(
        'a %s filter that drops the combined tool keeps the wrapper it hides',
        (filter) => {
            expect(roster(allowing(filter, ['test-trends']))).toContain('test-trends')
        }
    )

    it.each([
        ['excludes the combined tool', { excludeTools: ['test-analytics'] }],
        ['lacks a scope only the combined tool needs', { scopes: ['query:read'] }],
    ])('a caller who %s keeps the wrapper it hides', (_label, options) => {
        expect(roster(options)).toContain('test-trends')
    })

    it('drops a combined tool when the caller excludes a wrapper it runs', () => {
        expect(roster({ excludeTools: ['test-web-overview'] })).not.toContain('test-analytics')
    })

    it('keeps the other wrappers when the caller excludes one a combined tool runs', () => {
        expect(roster({ excludeTools: ['test-web-overview'] })).toContain('test-trends')
    })

    it('hides a wrapper while the combined tool that replaces it is listed', () => {
        expect(roster({})).not.toContain('test-trends')
    })

    it('does not report a kept wrapper as flag-gated', () => {
        const gated = getFlagGatedTools({ definitions, featureFlags, tools: ['test-trends'] })

        expect(gated.map((tool) => tool.name)).not.toContain('test-trends')
    })
})
