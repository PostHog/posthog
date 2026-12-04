import type { z } from 'zod'

import type { ApiClient, GroupType } from '@/api/client'
import type { Schemas } from '@/api/generated'
import type { ScopedCache } from '@/lib/cache/ScopedCache'
import type { AnalyticsEvent } from '@/lib/posthog/analytics'
import type { SessionManager } from '@/lib/SessionManager'
import type { StateManager } from '@/lib/StateManager'
import type { PrefixedString } from '@/lib/types'
import type { ApiRedactedPersonalApiKey, ApiUser } from '@/schema/api'

export type CloudRegion = 'us' | 'eu'

export type SessionState = {
    uuid: string
}

// Null clears a selection without restoring the pin; undefined means no override was saved.
export type SessionScopedState = {
    // Defaults are separate from explicit switches so delayed initialization cannot undo a switch.
    defaultContext: { organizationId?: string; projectId?: number } | undefined
    defaultProjectId: number | undefined
    activeProjectId: string | null | undefined
    activeOrgId: string | null | undefined
    appliedPinProjectId: string | undefined
    appliedPinOrgId: string | undefined
}

export type DefaultContextState = Pick<SessionScopedState, 'defaultContext' | 'defaultProjectId'>

export type CredentialDefaultsState = DefaultContextState & {
    /** When a read of the frozen project last succeeded or failed without showing it was lost. */
    defaultCheckedAt: number | undefined
}

/**
 * The resolver snapshots the session selection and optional pin per request.
 * The token cache is shared across sessions, so it cannot hold their selections.
 */
export type PinnedActiveContext = {
    /** The org and project ids that the request params, or the session's saved pin, pinned. */
    pin: { organizationId?: string | undefined; projectId?: string | undefined }
    /** True when an MCP session records switches across requests. */
    sessionScoped: boolean
    /** Effective ids for this request. A switch updates them in place. */
    orgId?: string | undefined
    projectId?: string | undefined
}

export type CachedUser = ApiUser
export type CachedOrg = Schemas.Organization
export type CachedProject = Schemas.ProjectBackwardCompat

/** An unread field is undefined and keeps its search guidance, so a failed read never hides content. */
export type BusinessKnowledgeContent = {
    hasSources?: boolean | undefined
    hasRepositories?: boolean | undefined
}

export type MetricCatalogContent = {
    hasMetrics: boolean
}

export type OrgDataFreshness = Pick<Schemas.DataFreshnessProject, 'team_id' | 'freshness'>[]

export type State = {
    projectId: string | undefined
    orgId: string | undefined
    distinctId: string | undefined
    region: CloudRegion | undefined
    apiKey: ApiRedactedPersonalApiKey | undefined
    apiKeyFetchedAt: number | undefined
    /**
     * Set only when the credential is a project secret API key (`phs_`), which a customer's agent uses
     * to read business knowledge. It holds the ID of the project that key was created in. Other
     * credentials never set it: their project comes from `projectId`.
     */
    projectSecretKeyProjectId: string | undefined
    clientName: string | undefined
    oauthClientId: string | undefined
    mcpClientName: string | undefined
    mcpClientVersion: string | undefined
    mcpProtocolVersion: string | undefined
    mcpConsumer: string | undefined
    mcpVendorClient: string | undefined
} & Record<PrefixedString<'session'>, SessionState> &
    Record<PrefixedString<'groupTypes'>, GroupType[] | undefined> &
    Record<PrefixedString<'groupTypesFetchedAt'>, number | undefined> &
    Record<PrefixedString<'cachedUser'>, CachedUser | undefined> &
    Record<PrefixedString<'cachedUserFetchedAt'>, number | undefined> &
    Record<PrefixedString<'cachedOrg'>, CachedOrg | undefined> &
    Record<PrefixedString<'cachedOrgFetchedAt'>, number | undefined> &
    Record<PrefixedString<'cachedProject'>, CachedProject | undefined> &
    Record<PrefixedString<'cachedProjectFetchedAt'>, number | undefined> &
    Record<PrefixedString<'integrationKinds'>, string[] | undefined> &
    Record<PrefixedString<'integrationKindsFetchedAt'>, number | undefined> &
    Record<PrefixedString<'gatewayTools'>, Schemas.AvailableToolsResponse | undefined> &
    Record<PrefixedString<'gatewayToolsFetchedAt'>, number | undefined> &
    Record<PrefixedString<'businessKnowledgeContent'>, BusinessKnowledgeContent | undefined> &
    Record<PrefixedString<'businessKnowledgeContentFetchedAt'>, number | undefined> &
    Record<PrefixedString<'metricCatalog'>, MetricCatalogContent | undefined> &
    Record<PrefixedString<'metricCatalogFetchedAt'>, number | undefined> &
    Record<PrefixedString<'orgDataFreshness'>, OrgDataFreshness | undefined> &
    Record<PrefixedString<'orgDataFreshnessFetchedAt'>, number | undefined> &
    Record<PrefixedString<'inboxForYouCount'>, number | undefined> &
    Record<PrefixedString<'inboxForYouCountFetchedAt'>, number | undefined>

export type Env = {
    /**
     * Custom API base URL for self-hosted PostHog instances.
     *
     * WARNING: In PostHog Production, this should NOT be set.
     * The code automatically handles US/EU region routing via getAuthorizationServerUrl().
     * Only set this for self-hosted PostHog deployments.
     */
    POSTHOG_API_BASE_URL: string | undefined
    /**
     * Public-facing PostHog URL used when rendering links the user clicks
     * (e.g. `_posthogUrl` in tool responses).
     *
     * When `POSTHOG_API_BASE_URL` is set to a cluster-internal hostname for outbound
     * API traffic (the Hono deployment in PostHog Production), this should be set to
     * the corresponding public URL (e.g. https://us.posthog.com) so rendered links
     * remain clickable. Falls back to `POSTHOG_API_BASE_URL` when unset.
     */
    POSTHOG_PUBLIC_URL: string | undefined
    /**
     * Base URL for serving MCP UI app static assets.
     * When using Workers Static Assets, this is the Worker's own public URL.
     * Example: https://mcp.posthog.com
     */
    MCP_APPS_BASE_URL: string | undefined
    /**
     * PostHog base URL for MCP Apps analytics (used for CSP and analytics ingestion).
     * For local development, set to http://localhost:8010.
     */
    POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: string | undefined
    /**
     * PostHog API token for MCP Apps analytics (used for CSP and analytics ingestion).
     */
    POSTHOG_UI_APPS_TOKEN: string | undefined
    /**
     * PostHog API key for dev/self-hosted analytics.
     * Falls back to the production US key if not set.
     */
    POSTHOG_ANALYTICS_API_KEY: string | undefined
    /**
     * PostHog host for dev/self-hosted analytics.
     * Falls back to the production US host if not set.
     */
    POSTHOG_ANALYTICS_HOST: string | undefined
    /** Override the published product skills archive, primarily for local development. */
    POSTHOG_MCP_SKILLS_URL?: string | undefined
    POSTHOG_MCP_SKILLS_SHA256?: string | undefined
    /** `off` serves the product skills archive without the context-mill omnibus overlay. */
    POSTHOG_MCP_OMNIBUS_SKILLS?: string | undefined
    POSTHOG_MCP_LOCAL_SKILLS_URL?: string | undefined
}

export type Context = {
    api: ApiClient
    cache: ScopedCache<State>
    env: Env
    stateManager: StateManager
    sessionManager: SessionManager
    /**
     * Resolve the current user's PostHog distinct ID. Cached by the MCP class —
     * safe to call repeatedly. Exposed on the context so tool handlers (e.g. the
     * exec wrapper) can attach `_analytics` without depending on the MCP class.
     */
    getDistinctId: () => Promise<string>
    /**
     * Capture a PostHog analytics event with the same context (mcp_client_name,
     * session id, $groups, etc.) that the MCP class attaches to its own events.
     * Best-effort — never throws and silently swallows failures so analytics
     * cannot fail a tool call. Workspace context is auto-resolved from the
     * stateManager when not provided.
     */
    trackEvent: (event: AnalyticsEvent, properties?: Record<string, unknown>) => Promise<void>
    /**
     * Whether this request shows the Self-driving inbox line, so a tool hook can add inbox context in the same arm.
     * Set by the request state resolver from `isInboxNudgeShown`; absent elsewhere, such as in the CLI.
     */
    inboxNudgeShown?: boolean
    /**
     * Which PostHog connection this context runs through, when it runs through one at all. Set only
     * by the forwarded context (see lib/connection-forwarding.ts); absent on a local call.
     */
    connection?: {
        /** Project on this side that owns the connection. */
        localProjectId: string
        /** Integration id of the connection. */
        connectionId: string
    }
    /** The caller's tool roster, set per call by the tool executor. Absent where no roster is known, such as the CLI. */
    tools?: readonly Pick<Tool<ZodObjectAny>, 'name' | 'schema' | '_meta'>[]
}

export type Tool<TSchema extends z.ZodType = z.ZodType, TResult = unknown> = {
    name: string
    title: string
    description: string
    searchKeywords?: string[]
    schema: TSchema
    /**
     * JSON Schema to advertise instead of deriving one from `schema`. Set for proxied
     * third-party tools, whose contract is defined upstream as JSON Schema: their `schema`
     * is permissive (the upstream server validates), so deriving from it would describe
     * nothing. PostHog's own tools leave this unset and stay Zod-derived.
     */
    rawInputSchema?: Record<string, unknown>
    /** Short top-level field descriptions for exec `info`; each must point to `schema <tool> <field>`, which keeps the full text. */
    infoFieldDescriptions?: Record<string, string>
    handler: (context: Context, params: z.infer<TSchema>) => Promise<TResult>
    scopes: string[]
    annotations: {
        destructiveHint: boolean
        idempotentHint: boolean
        openWorldHint: boolean
        readOnlyHint: boolean
    }
    _meta?: ToolMeta
    /** Appended to the `render-ui` result so the model knows what the rendered app already shows. */
    renderedNote?: string
}

export type ToolBase<TSchema extends z.ZodType = z.ZodType, TResult = unknown> = Omit<
    Tool<TSchema, TResult>,
    'title' | 'description' | 'scopes' | 'annotations'
> & {
    _meta?: ToolMeta
}

export type ZodObjectAny = z.ZodType<any>

export type ToolUiMeta = {
    resourceUri: string
    visibility?: ('model' | 'app')[]
}

export const POSTHOG_META_KEY = 'com.posthog.mcp' as const
export const POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY = '__formatted_results_override' as const
export const POSTHOG_INFORMATIONAL_RESPONSE_KEY = '__informational_response' as const
export const POSTHOG_TEXT_PROJECTION_KEY = '__text_projection' as const

export type PostHogToolMeta = {
    /**
     * Output format for the tool response.
     * `'optimized'` surfaces the LLM-friendly formatter output (from `ee/hogai/context/insight/format/`)
     * via `formatted_results` when available; `'json'` returns raw JSON-stringified content. When unset,
     * the text content is TOON-encoded by default.
     */
    outputFormat?: 'optimized' | 'json'
    /** Per-kind `outputFormat` for a tool that runs several query kinds, keyed on the call's `query.kind`. */
    outputFormatByKind?: Record<string, 'optimized' | 'json'>
    /** The query kinds the tool runs. */
    queryKinds?: string[]
    /** The argument that holds the query. Without it, the query's fields are the tool's own arguments. */
    queryArgument?: 'query'
}

export type ToolMeta = {
    // Legacy flat key for MCP Apps compatibility (ui/resourceUri)
    'ui/resourceUri'?: string
    // New non-legacy key for MCP Apps
    ui?: ToolUiMeta

    /** PostHog-specific tool metadata under a namespaced key. */
    [POSTHOG_META_KEY]?: PostHogToolMeta
}
