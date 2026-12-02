/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `auto` - Auto-approved
 * * `approved` - Approved
 * * `pending` - Awaiting approval
 * * `blocked` - Blocked
 */
export type MCPAuditDecisionEnumApi = (typeof MCPAuditDecisionEnumApi)[keyof typeof MCPAuditDecisionEnumApi]

export const MCPAuditDecisionEnumApi = {
    Auto: 'auto',
    Approved: 'approved',
    Pending: 'pending',
    Blocked: 'blocked',
} as const

/**
 * * `human` - Human
 * * `service_account` - Service account
 */
export type UserTypeEnumApi = (typeof UserTypeEnumApi)[keyof typeof UserTypeEnumApi]

export const UserTypeEnumApi = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

/**
 * * `engineering` - Engineering
 * * `data` - Data
 * * `product` - Product Management
 * * `founder` - Founder
 * * `leadership` - Leadership
 * * `marketing` - Marketing
 * * `sales` - Sales / Success
 * * `student` - Student
 * * `other` - Other
 */
export type RoleAtOrganizationEnumApi = (typeof RoleAtOrganizationEnumApi)[keyof typeof RoleAtOrganizationEnumApi]

export const RoleAtOrganizationEnumApi = {
    Engineering: 'engineering',
    Data: 'data',
    Product: 'product',
    Founder: 'founder',
    Leadership: 'leadership',
    Marketing: 'marketing',
    Sales: 'sales',
    Student: 'student',
    Other: 'other',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

/**
 * @nullable
 */
export type UserBasicApiHedgehogConfig = { [key: string]: unknown } | null

export interface UserBasicApi {
    readonly id: number
    readonly uuid: string
    /**
     * @maxLength 200
     * @nullable
     */
    distinct_id?: string | null
    /** Whether this user is a human or a service account.
     *
     * * `human` - Human
     * * `service_account` - Service account */
    readonly type: UserTypeEnumApi
    /** @maxLength 150 */
    first_name?: string
    /** @maxLength 150 */
    last_name?: string
    /** @maxLength 254 */
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    readonly hedgehog_config: UserBasicApiHedgehogConfig
    role_at_organization?: RoleAtOrganizationEnumApi | BlankEnumApi | null
}

export interface AuditActorServiceAccountApi {
    /** Service account id. */
    id: string
    /** Agent display name. */
    name: string
    /** Agent identity handle. */
    handle: string
}

/**
 * * `personal` - Personal
 * * `team` - Team
 */
export type MCPAgentGrantScopeEnumApi = (typeof MCPAgentGrantScopeEnumApi)[keyof typeof MCPAgentGrantScopeEnumApi]

export const MCPAgentGrantScopeEnumApi = {
    Personal: 'personal',
    Team: 'team',
} as const

export const MCPAuditEventApiGrantScope = { ...MCPAgentGrantScopeEnumApi, ...BlankEnumApi } as const
export interface MCPAuditEventApi {
    readonly id: string
    readonly created_at: string
    /** Gateway server name at call time (denormalized). */
    readonly server_name: string
    /** Tool that was called. */
    readonly tool_name: string
    /** How the gateway decided the call.
     *
     * * `auto` - Auto-approved
     * * `approved` - Approved
     * * `pending` - Awaiting approval
     * * `blocked` - Blocked */
    readonly decision: MCPAuditDecisionEnumApi
    /** Member who made the call, if any. */
    readonly actor_user: UserBasicApi | null
    /** Agent that made the call, if any. Null for member calls. */
    readonly actor_service_account: AuditActorServiceAccountApi | null
    /** Denormalized actor label (email or handle) that survives deletion. */
    readonly actor_label: string
    /** Member whose connection an agent call used. Null for member calls and for owners whose account has since been deleted. */
    readonly credential_owner: UserBasicApi | null
    /** Scope of the agent grant the call used. Blank for member calls.
     *
     * * `personal` - Personal
     * * `team` - Team */
    readonly grant_scope: (typeof MCPAuditEventApiGrantScope)[keyof typeof MCPAuditEventApiGrantScope]
}

export interface PaginatedMCPAuditEventListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPAuditEventApi[]
}

export interface AuditCountsApi {
    /** Every audited tool call visible to the requesting user. */
    all: number
    /** Visible calls made by service accounts. */
    agents: number
    /** Visible calls that were approved or are awaiting approval. */
    approvals: number
    /** Visible calls the gateway blocked. */
    blocked: number
}

/**
 * * `allow` - Allow all
 * * `user` - Member decides
 * * `ask` - Ask for destructive
 * * `block` - Block destructive
 */
export type MCPPolicyPresetEnumApi = (typeof MCPPolicyPresetEnumApi)[keyof typeof MCPPolicyPresetEnumApi]

export const MCPPolicyPresetEnumApi = {
    Allow: 'allow',
    User: 'user',
    Ask: 'ask',
    Block: 'block',
} as const

export const TeamMCPGatewayConfigApiMemberDefaultPreset = { ...MCPPolicyPresetEnumApi, ...BlankEnumApi } as const
export const TeamMCPGatewayConfigApiAgentDefaultPreset = { ...MCPPolicyPresetEnumApi, ...BlankEnumApi } as const
export interface TeamMCPGatewayConfigApi {
    /** Whether non-admin members may register custom MCP servers with the gateway. */
    allow_custom_servers?: boolean
    /** Whether non-admin members may share their available MCP connections with agents and manage agent tool policies. */
    allow_member_agent_access?: boolean
    /** Whether servers with no gateway registration — including catalog templates published later — are enabled for the team. A registered server's own toggle always wins. */
    default_servers_enabled?: boolean
    /** Baseline preset for members. Empty until an admin applies one from Team settings.
     *
     * * `allow` - Allow all
     * * `user` - Member decides
     * * `ask` - Ask for destructive
     * * `block` - Block destructive */
    member_default_preset?: (typeof TeamMCPGatewayConfigApiMemberDefaultPreset)[keyof typeof TeamMCPGatewayConfigApiMemberDefaultPreset]
    /** Baseline preset deriving default policies for tools an agent has no explicit row for.
     *
     * * `allow` - Allow all
     * * `user` - Member decides
     * * `ask` - Ask for destructive
     * * `block` - Block destructive */
    agent_default_preset?: (typeof TeamMCPGatewayConfigApiAgentDefaultPreset)[keyof typeof TeamMCPGatewayConfigApiAgentDefaultPreset]
    /** Catalog template ids that already have a gateway registration, including registrations hidden from the requesting member. Clients use this list to avoid presenting disabled or revoked templates as new. */
    readonly registered_template_ids: readonly string[]
    /** Whether the requesting user can administer the gateway (org admin or explicit project admin). */
    readonly is_admin: boolean
}

/**
 * * `members` - members
 * * `agents` - agents
 */
export type AudienceEnumApi = (typeof AudienceEnumApi)[keyof typeof AudienceEnumApi]

export const AudienceEnumApi = {
    Members: 'members',
    Agents: 'agents',
} as const

export interface ApplyPresetApi {
    /** Which audience's baseline to overwrite.
     *
     * * `members` - members
     * * `agents` - agents */
    audience: AudienceEnumApi
    /** Preset to apply.
     *
     * * `allow` - Allow all
     * * `user` - Member decides
     * * `ask` - Ask for destructive
     * * `block` - Block destructive */
    preset: MCPPolicyPresetEnumApi
}

export interface SetAllServersEnabledApi {
    /** True enables every MCP server for the team; false disables them all. Applies to every registered server and becomes the default for untouched and future catalog servers. */
    enabled: boolean
}

export const GatewayConfigUpdateApiMemberDefaultPreset = { ...MCPPolicyPresetEnumApi, ...BlankEnumApi } as const
export const GatewayConfigUpdateApiAgentDefaultPreset = { ...MCPPolicyPresetEnumApi, ...BlankEnumApi } as const
export interface GatewayConfigUpdateApi {
    /** Whether non-admin members may register custom MCP servers. */
    allow_custom_servers?: boolean
    /** Whether non-admin members may share their available MCP connections with agents and manage agent tool policies. */
    allow_member_agent_access?: boolean
    /** Whether servers with no gateway registration — including catalog templates published later — are enabled for the team. A registered server's own toggle always wins. */
    default_servers_enabled?: boolean
    /** Baseline preset for members.
     *
     * * `allow` - Allow all
     * * `user` - Member decides
     * * `ask` - Ask for destructive
     * * `block` - Block destructive */
    member_default_preset?: (typeof GatewayConfigUpdateApiMemberDefaultPreset)[keyof typeof GatewayConfigUpdateApiMemberDefaultPreset]
    /** Baseline preset for agents.
     *
     * * `allow` - Allow all
     * * `user` - Member decides
     * * `ask` - Ask for destructive
     * * `block` - Block destructive */
    agent_default_preset?: (typeof GatewayConfigUpdateApiAgentDefaultPreset)[keyof typeof GatewayConfigUpdateApiAgentDefaultPreset]
}

/**
 * One team member's gateway posture (admin overview).
 */
export interface GatewayMemberSummaryApi {
    /** The member. */
    user: UserBasicApi
    /** Whether the member is an organization admin or owner. */
    is_org_admin: boolean
    /** Gateway servers the member has a personal connection to. */
    connected_server_ids: string[]
    /** Gateway servers an admin turned off for this member. */
    revoked_server_ids: string[]
}

export interface PaginatedGatewayMemberSummaryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: GatewayMemberSummaryApi[]
}

export interface MemberAccessUpdateApi {
    /** Gateway server to toggle for the member. */
    gateway_server_id: string
    /** False turns the server off for the member; true restores it. */
    enabled: boolean
}

/**
 * * `everyone` - Everyone
 * * `members` - Members
 * * `agents` - Agents
 */
export type AppliesToEnumApi = (typeof AppliesToEnumApi)[keyof typeof AppliesToEnumApi]

export const AppliesToEnumApi = {
    Everyone: 'everyone',
    Members: 'members',
    Agents: 'agents',
} as const

/**
 * * `needs_approval` - Require approval
 * * `do_not_use` - Block
 */
export type EffectEnumApi = (typeof EffectEnumApi)[keyof typeof EffectEnumApi]

export const EffectEnumApi = {
    NeedsApproval: 'needs_approval',
    DoNotUse: 'do_not_use',
} as const

export interface MCPOrgRuleApi {
    readonly id: string
    /**
     * Short rule name shown wherever the rule locks a tool.
     * @maxLength 200
     */
    name: string
    /** Why this guardrail exists. */
    description?: string
    /** Audience the rule constrains.
     *
     * * `everyone` - Everyone
     * * `members` - Members
     * * `agents` - Agents */
    applies_to?: AppliesToEnumApi
    /** State the rule forces on matching tools.
     *
     * * `needs_approval` - Require approval
     * * `do_not_use` - Block */
    effect?: EffectEnumApi
    /**
     * fnmatch pattern against tool names. Blank matches destructive tools heuristically.
     * @maxLength 400
     */
    tool_pattern?: string
    /** Disabled rules are kept but not evaluated. */
    enabled?: boolean
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedMCPOrgRuleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPOrgRuleApi[]
}

export interface PatchedMCPOrgRuleApi {
    readonly id?: string
    /**
     * Short rule name shown wherever the rule locks a tool.
     * @maxLength 200
     */
    name?: string
    /** Why this guardrail exists. */
    description?: string
    /** Audience the rule constrains.
     *
     * * `everyone` - Everyone
     * * `members` - Members
     * * `agents` - Agents */
    applies_to?: AppliesToEnumApi
    /** State the rule forces on matching tools.
     *
     * * `needs_approval` - Require approval
     * * `do_not_use` - Block */
    effect?: EffectEnumApi
    /**
     * fnmatch pattern against tool names. Blank matches destructive tools heuristically.
     * @maxLength 400
     */
    tool_pattern?: string
    /** Disabled rules are kept but not evaluated. */
    enabled?: boolean
    readonly created_at?: string
    readonly updated_at?: string
}

/**
 * * `business` - Business Operations
 * * `data` - Data & Analytics
 * * `design` - Design & Content
 * * `dev` - Developer Tools & APIs
 * * `infra` - Infrastructure
 * * `productivity` - Productivity & Collaboration
 */
export type MCPServerCategoryEnumApi = (typeof MCPServerCategoryEnumApi)[keyof typeof MCPServerCategoryEnumApi]

export const MCPServerCategoryEnumApi = {
    Business: 'business',
    Data: 'data',
    Design: 'design',
    Dev: 'dev',
    Infra: 'infra',
    Productivity: 'productivity',
} as const

/**
 * * `api_key` - API Key
 * * `oauth` - OAuth
 */
export type MCPAuthTypeEnumApi = (typeof MCPAuthTypeEnumApi)[keyof typeof MCPAuthTypeEnumApi]

export const MCPAuthTypeEnumApi = {
    ApiKey: 'api_key',
    Oauth: 'oauth',
} as const

/**
 * One member's personal connection to a gateway server.
 */
export interface GatewayConnectionApi {
    /** Installation row backing this connection. */
    installation_id: string
    /** The member who connected. */
    user: UserBasicApi
    /**
     * When this connection last proxied a tool call. Null if never used.
     * @nullable
     */
    last_used_at: string | null
    /** True when the OAuth round-trip has not completed yet. */
    pending_oauth: boolean
    /** True when the stored token was invalidated and needs reauth. */
    needs_reauth: boolean
}

/**
 * The requesting user's own connection to a gateway server.
 */
export interface GatewayYourConnectionApi {
    /** The caller's installation row for this server. */
    installation_id: string
    /** Per-connection switch — false when self-disabled. */
    is_enabled: boolean
    /** True when the OAuth round-trip has not completed yet. */
    pending_oauth: boolean
    /** True when the stored token was invalidated and needs reauth. */
    needs_reauth: boolean
    /**
     * When the caller last proxied a call through this connection.
     * @nullable
     */
    last_used_at: string | null
}

/**
 * * `active` - Active
 * * `paused` - Paused
 */
export type MCPServiceAccountStatusEnumApi =
    (typeof MCPServiceAccountStatusEnumApi)[keyof typeof MCPServiceAccountStatusEnumApi]

export const MCPServiceAccountStatusEnumApi = {
    Active: 'active',
    Paused: 'paused',
} as const

/**
 * One agent's access to a gateway server, on behalf of one member.
 */
export interface GatewayAgentAccessApi {
    /** Service account granted access. */
    service_account_id: string
    /** The member whose connection the agent uses. */
    user: UserBasicApi
    /** 'personal' lets the agent use this connection only when working for the member who shared it. 'team' lets it use the connection for the whole project's agent runs.
     *
     * * `personal` - Personal
     * * `team` - Team */
    scope: MCPAgentGrantScopeEnumApi
    /** Agent display name. */
    name: string
    /** Agent identity handle, e.g. posthog-support. */
    handle: string
    /** active, or paused (all access off).
     *
     * * `active` - Active
     * * `paused` - Paused */
    status: MCPServiceAccountStatusEnumApi
    /**
     * When the agent last made a call.
     * @nullable
     */
    last_active_at: string | null
    /** Member who shared this server with the agent. */
    granted_by: UserBasicApi | null
}

/**
 * A server registered in the team's gateway, with connection summary.
 */
export interface MCPGatewayServerApi {
    readonly id: string
    readonly name: string
    /** MCP server URL. Project admins and the member who registered the server get the full URL; other members get only its scheme and host. */
    readonly url: string
    readonly description: string
    readonly category: MCPServerCategoryEnumApi
    /** Fixed authentication type for catalog templates. Null for custom servers, where members choose.
     *
     * * `api_key` - API Key
     * * `oauth` - OAuth */
    readonly template_auth_type: MCPAuthTypeEnumApi | null
    /** How members connect to this server: the template's type for catalog servers, or the type the custom server was added with. Null only for custom servers registered before the type was recorded; members then choose. */
    readonly auth_type: MCPAuthTypeEnumApi | null
    /** True when this server is enabled and available to the project. */
    readonly is_team_enabled: boolean
    /** Deprecated brand icon key from the linked template. Empty for custom servers. */
    readonly icon_key: string
    /** Brand domain from the linked template. Empty for custom servers. */
    readonly icon_domain: string
    /** Documentation URL from the template. */
    readonly docs_url: string
    /**
     * Linked catalog template.
     * @nullable
     */
    readonly template_id: string | null
    /** Number of live tools known for this server. */
    readonly tool_count: number
    /** Members with a connection to this server. Only project admins receive this list. */
    readonly connections: readonly GatewayConnectionApi[]
    /** The requesting user's own connection, or null when not connected. */
    readonly your_connection: GatewayYourConnectionApi | null
    /** Agents this server is shared with. */
    readonly agents: readonly GatewayAgentAccessApi[]
    /** Ids of members whose access an admin has turned off. Only project admins receive this list. */
    readonly revoked_user_ids: readonly number[]
    /** True when an admin has turned this server off for the requesting user. */
    readonly is_revoked_for_you: boolean
    /** Who registered the server. Null when that user was deleted. */
    readonly created_by: UserBasicApi | null
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedMCPGatewayServerListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPGatewayServerApi[]
}

export interface MCPGatewayServerUpdateApi {
    /**
     * Display name shown across the gateway.
     * @maxLength 200
     */
    name?: string
    /** Short description shown on server cards. */
    description?: string
    /** Catalog category used for filter chips.
     *
     * * `business` - Business Operations
     * * `data` - Data & Analytics
     * * `design` - Design & Content
     * * `dev` - Developer Tools & APIs
     * * `infra` - Infrastructure
     * * `productivity` - Productivity & Collaboration */
    category?: MCPServerCategoryEnumApi
    /** Whether the team can see and call the server. Turning it off also blocks agent access. */
    is_team_enabled?: boolean
}

export interface PatchedMCPGatewayServerUpdateApi {
    /**
     * Display name shown across the gateway.
     * @maxLength 200
     */
    name?: string
    /** Short description shown on server cards. */
    description?: string
    /** Catalog category used for filter chips.
     *
     * * `business` - Business Operations
     * * `data` - Data & Analytics
     * * `design` - Design & Content
     * * `dev` - Developer Tools & APIs
     * * `infra` - Infrastructure
     * * `productivity` - Productivity & Collaboration */
    category?: MCPServerCategoryEnumApi
    /** Whether the team can see and call the server. Turning it off also blocks agent access. */
    is_team_enabled?: boolean
}

/**
 * * `team` - Team default
 * * `member` - Member
 * * `agent` - Agent
 */
export type ScopeTypeEnumApi = (typeof ScopeTypeEnumApi)[keyof typeof ScopeTypeEnumApi]

export const ScopeTypeEnumApi = {
    Team: 'team',
    Member: 'member',
    Agent: 'agent',
} as const

/**
 * * `approved` - Approved
 * * `needs_approval` - Needs approval
 * * `do_not_use` - Do not use
 */
export type MCPToolApprovalStateEnumApi = (typeof MCPToolApprovalStateEnumApi)[keyof typeof MCPToolApprovalStateEnumApi]

export const MCPToolApprovalStateEnumApi = {
    Approved: 'approved',
    NeedsApproval: 'needs_approval',
    DoNotUse: 'do_not_use',
} as const

export interface ToolPolicyEntryApi {
    /**
     * Tool to set the policy for, up to 200 characters.
     * @maxLength 200
     */
    tool_name: string
    /** State to apply for this scope.
     *
     * * `approved` - Approved
     * * `needs_approval` - Needs approval
     * * `do_not_use` - Do not use */
    policy_state: MCPToolApprovalStateEnumApi
}

export interface GatewayPoliciesUpsertApi {
    /** Which scope to resolve: the team default, one member, or one agent.
     *
     * * `team` - Team default
     * * `member` - Member
     * * `agent` - Agent */
    scope_type?: ScopeTypeEnumApi
    /** Member scope target. Defaults to the requesting user. */
    scope_user_id?: number
    /** Agent scope target. Required when scope_type is agent. */
    scope_service_account_id?: string
    /**
     * Per-tool states to upsert for the scope. At most 1,000 entries per request.
     * @maxItems 1000
     */
    policies: ToolPolicyEntryApi[]
}

/**
 * * `rule` - rule
 * * `scope` - scope
 * * `team` - team
 * * `preset` - preset
 * * `legacy` - legacy
 * * `default` - default
 */
export type DecidedByEnumApi = (typeof DecidedByEnumApi)[keyof typeof DecidedByEnumApi]

export const DecidedByEnumApi = {
    Rule: 'rule',
    Scope: 'scope',
    Team: 'team',
    Preset: 'preset',
    Legacy: 'legacy',
    Default: 'default',
} as const

/**
 * JSON Schema describing the tool's input arguments.
 */
export type ResolvedToolPolicyApiInputSchema = { [key: string]: unknown }

/**
 * One tool with its effective policy for the requested scope.
 */
export interface ResolvedToolPolicyApi {
    /** Tool name as exposed by the upstream server. */
    tool_name: string
    /** Tool description from the upstream server. */
    description: string
    /** JSON Schema describing the tool's input arguments. */
    input_schema: ResolvedToolPolicyApiInputSchema
    /** Whether the canonical gateway heuristic treats this tool as destructive. */
    is_destructive: boolean
    /** Whether the tool only reads data: the server marks it readOnlyHint and its name starts with a read verb and has no write or destructive verb. */
    is_read_only: boolean
    /** Effective state for the scope.
     *
     * * `approved` - Approved
     * * `needs_approval` - Needs approval
     * * `do_not_use` - Do not use */
    policy_state: MCPToolApprovalStateEnumApi
    /** What the team-level chain (row or preset) yields, ignoring the scope. Null when the team imposes nothing.
     *
     * * `approved` - Approved
     * * `needs_approval` - Needs approval
     * * `do_not_use` - Do not use */
    team_state: MCPToolApprovalStateEnumApi | null
    /** True when no state is editable for this scope (a rule match or a Blocked team ceiling). */
    locked: boolean
    /** Which policy layer decided the state.
     *
     * * `rule` - rule
     * * `scope` - scope
     * * `team` - team
     * * `preset` - preset
     * * `legacy` - legacy
     * * `default` - default */
    decided_by: DecidedByEnumApi
    /** Matching org rule name, when decided_by is rule. */
    rule_name: string
    /** Matching org rule description, when decided_by is rule. */
    rule_description: string
}

export interface PaginatedResolvedToolPolicyListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ResolvedToolPolicyApi[]
}

export interface SetTemplateEnabledApi {
    /** Active catalog template to enable or disable for the team. */
    template_id: string
    /** True lets the team see and call the server; false hides it from members and blocks connections. */
    enabled: boolean
}

export type AgentKeyEnumApi = (typeof AgentKeyEnumApi)[keyof typeof AgentKeyEnumApi]

export const AgentKeyEnumApi = {
    Support: 'support',
    Scout: 'scout',
    Workflow: 'workflow',
} as const

/**
 * * `ready` - ready
 * * `pending_oauth` - pending_oauth
 * * `needs_reauth` - needs_reauth
 * * `disabled` - disabled
 * * `missing_credential` - missing_credential
 */
export type ConnectionStateEnumApi = (typeof ConnectionStateEnumApi)[keyof typeof ConnectionStateEnumApi]

export const ConnectionStateEnumApi = {
    Ready: 'ready',
    PendingOauth: 'pending_oauth',
    NeedsReauth: 'needs_reauth',
    Disabled: 'disabled',
    MissingCredential: 'missing_credential',
} as const

/**
 * A credential-safe summary of a server configured for an agent.
 */
export interface MCPServiceAccountServerApi {
    /** Gateway server granted to the agent. */
    id: string
    /** The member whose connection the agent uses. */
    shared_by: UserBasicApi
    /** 'personal' lets the agent use this connection only when working for the member who shared it. 'team' lets it use the connection for the whole project's agent runs.
     *
     * * `personal` - Personal
     * * `team` - Team */
    scope: MCPAgentGrantScopeEnumApi
    /** Server display name. */
    name: string
    /** Server description. */
    description: string
    /** MCP server URL. Clients derive a brand icon from it when icon_domain is empty. Project admins, the member who registered the server, and the member who shared it get the full URL; other members get only its scheme and host. */
    url: string
    /** Deprecated brand icon key. Empty for custom servers. */
    icon_key: string
    /** Brand domain. Empty for custom servers. */
    icon_domain: string
    /** Whether the credential delegated to the agent is ready to use.
     *
     * * `ready` - ready
     * * `pending_oauth` - pending_oauth
     * * `needs_reauth` - needs_reauth
     * * `disabled` - disabled
     * * `missing_credential` - missing_credential */
    connection_state: ConnectionStateEnumApi
    /** Whether agent runs can use this grant: the server is enabled for the project and an admin has not revoked the sharing member's access. Independent of connection_state, which reports credential health. */
    reachable: boolean
}

export interface MCPServiceAccountApi {
    readonly id: string
    readonly name: string
    readonly description: string
    /** Stable internal identity handle for this PostHog agent. */
    readonly handle: string
    /** Stable PostHog agent identifier. */
    readonly agent_key: AgentKeyEnumApi
    /** active, or paused (all MCP access off).
     *
     * * `active` - Active
     * * `paused` - Paused */
    readonly status: MCPServiceAccountStatusEnumApi
    /** Gateway servers configured for this agent. */
    readonly server_ids: readonly string[]
    /** Credential-safe summaries of the gateway servers configured for this agent. */
    readonly servers: readonly MCPServiceAccountServerApi[]
    /**
     * When the agent last made a call through the gateway.
     * @nullable
     */
    readonly last_active_at: string | null
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedMCPServiceAccountListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPServiceAccountApi[]
}

export interface MCPServiceAccountUpdateApi {
    /** active, or paused (all MCP access off).
     *
     * * `active` - Active
     * * `paused` - Paused */
    status?: MCPServiceAccountStatusEnumApi
}

export interface PatchedMCPServiceAccountUpdateApi {
    /** active, or paused (all MCP access off).
     *
     * * `active` - Active
     * * `paused` - Paused */
    status?: MCPServiceAccountStatusEnumApi
}

export interface ServiceAccountAccessUpdateApi {
    /** Gateway server to share or stop sharing. */
    gateway_server_id: string
    /** True shares the caller's own connection with the agent, false removes the caller's share. */
    enabled: boolean
    /** Applies to the caller's own share, and only alongside enabled=true. 'personal' lets the agent use the connection when it works for the caller. 'team' lets it use the connection for the whole project's agent runs, including runs nobody started. It never lets another person use the connection. Defaults to personal, so re-sharing without this field resets the caller's share to personal.
     *
     * * `personal` - Personal
     * * `team` - Team */
    scope?: MCPAgentGrantScopeEnumApi
    /** Only valid with enabled=false. Removes every member's share of this server with this agent, along with the agent's tool policies for it. Project admins only. */
    all?: boolean
    /**
     * Optional agent-scope tool policies to set alongside the grant. At most 1,000 entries per request.
     * @maxItems 1000
     */
    policies?: ToolPolicyEntryApi[]
}

/**
 * * `personal` - Personal
 * * `shared` - Shared
 */
export type MCPServerInstallationScopeEnumApi =
    (typeof MCPServerInstallationScopeEnumApi)[keyof typeof MCPServerInstallationScopeEnumApi]

export const MCPServerInstallationScopeEnumApi = {
    Personal: 'personal',
    Shared: 'shared',
} as const

export interface MCPServerInstallationApi {
    readonly id: string
    /** @nullable */
    readonly template_id: string | null
    /**
     * ID of the MCP server this connection belongs to. The MCP server page takes this ID, not the connection id. Null for older connections that are not linked to a server yet.
     * @nullable
     */
    readonly gateway_server_id: string | null
    readonly name: string
    /** Deprecated: use icon_domain instead. Lowercase key from the linked template for clients that still render bundled icon assets. Empty if custom install (no template). */
    readonly icon_key: string
    /** Brand domain from the linked template, rendered via the logo.dev icon proxy. Empty if custom install (no template). */
    readonly icon_domain: string
    /** @maxLength 200 */
    display_name?: string
    /** URL of the MCP server. Only the installation owner and project admins get the full URL, which can carry a credential. Everyone else gets its origin (scheme and host). Match an installation to its server by gateway_server_id or template_id, not by URL. */
    readonly url: string
    /** Installation description, falling back to the linked template description. */
    readonly description: string
    auth_type?: MCPAuthTypeEnumApi
    is_enabled?: boolean
    readonly scope: MCPServerInstallationScopeEnumApi
    /** True when the requesting user owns this installation. Lets clients gate owner-only controls instead of surfacing 403s. */
    readonly is_owner: boolean
    readonly needs_reauth: boolean
    readonly pending_oauth: boolean
    readonly proxy_url: string
    /** Number of live (non-removed) tools exposed by this installation. */
    readonly tool_count: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedMCPServerInstallationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPServerInstallationApi[]
}

export interface PatchedMCPServerInstallationUpdateApi {
    display_name?: string
    description?: string
    is_enabled?: boolean
}

/**
 * Arguments object passed straight to the tool, matching its input schema.
 */
export type CallToolRequestApiArguments = { [key: string]: unknown }

export interface CallToolRequestApi {
    /**
     * Name of the tool to invoke, exactly as the upstream server reports it.
     * @maxLength 200
     */
    tool_name: string
    /** Arguments object passed straight to the tool, matching its input schema. */
    arguments?: CallToolRequestApiArguments
}

export type CallToolResponseApiContentItem = { [key: string]: unknown }

/**
 * Structured result the tool returned alongside `content`, when it provides one.
 * @nullable
 */
export type CallToolResponseApiStructuredContent = { [key: string]: unknown } | null

export interface CallToolResponseApi {
    /** MCP content blocks the tool returned, in upstream order. */
    content: CallToolResponseApiContentItem[]
    /** True when the tool itself reported failure (for example bad arguments). The call reached the server; read `content` for the reason. */
    is_error: boolean
    /**
     * Structured result the tool returned alongside `content`, when it provides one.
     * @nullable
     */
    structured_content?: CallToolResponseApiStructuredContent
}

/**
 * * `needs_approval` - needs_approval
 * * `disabled` - disabled
 * * `removed` - removed
 * * `upstream_error` - upstream_error
 */
export type CallToolBlockedReasonEnumApi =
    (typeof CallToolBlockedReasonEnumApi)[keyof typeof CallToolBlockedReasonEnumApi]

export const CallToolBlockedReasonEnumApi = {
    NeedsApproval: 'needs_approval',
    Disabled: 'disabled',
    Removed: 'removed',
    UpstreamError: 'upstream_error',
} as const

export interface CallToolBlockedApi {
    /** Why the call was refused, phrased for the calling agent. */
    detail: string
    /** Machine-readable refusal cause, so callers can prompt for approval instead of retrying.
     *
     * * `needs_approval` - needs_approval
     * * `disabled` - disabled
     * * `removed` - removed
     * * `upstream_error` - upstream_error */
    reason: CallToolBlockedReasonEnumApi
}

export interface MCPServerInstallationToolApi {
    readonly id: string
    readonly tool_name: string
    readonly display_name: string
    readonly description: string
    readonly input_schema: unknown
    /** Effective state after applying the team ceiling. */
    readonly approval_state: MCPToolApprovalStateEnumApi
    /** Team-admin ceiling for this tool. Null when the team imposes no ceiling. */
    readonly team_state: MCPToolApprovalStateEnumApi | null
    /** True when a rule or Blocked team ceiling leaves no editable state. */
    readonly locked: boolean
    /** Policy layer that decided the effective state. */
    readonly decided_by: string
    readonly last_seen_at: string
    /** @nullable */
    readonly removed_at: string | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedMCPServerInstallationToolListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPServerInstallationToolApi[]
}

/**
 * * `approved` - approved
 * * `needs_approval` - needs_approval
 * * `do_not_use` - do_not_use
 */
export type ToolApprovalUpdateApprovalStateEnumApi =
    (typeof ToolApprovalUpdateApprovalStateEnumApi)[keyof typeof ToolApprovalUpdateApprovalStateEnumApi]

export const ToolApprovalUpdateApprovalStateEnumApi = {
    Approved: 'approved',
    NeedsApproval: 'needs_approval',
    DoNotUse: 'do_not_use',
} as const

export interface PatchedToolApprovalUpdateApi {
    approval_state?: ToolApprovalUpdateApprovalStateEnumApi
}

/**
 * JSON Schema for the tool's arguments.
 */
export type AvailableToolApiInputSchema = { [key: string]: unknown }

/**
 * MCP tool annotations the upstream server declared (destructiveHint, readOnlyHint, ...). Advisory only — policy may escalate them, never loosen them.
 */
export type AvailableToolApiAnnotations = { [key: string]: unknown }

export interface AvailableToolApi {
    /** Tool name as the upstream server reports it. */
    name: string
    /** Upstream tool description. */
    description: string
    /** JSON Schema for the tool's arguments. */
    input_schema: AvailableToolApiInputSchema
    /** MCP tool annotations the upstream server declared (destructiveHint, readOnlyHint, ...). Advisory only — policy may escalate them, never loosen them. */
    annotations: AvailableToolApiAnnotations
    /** Effective gateway state. `needs_approval` tools are listed so callers can explain why a call would fail rather than pretending the capability is missing.
     *
     * * `approved` - Approved
     * * `needs_approval` - Needs approval
     * * `do_not_use` - Do not use */
    approval_state: MCPToolApprovalStateEnumApi
}

export interface AvailableServerApi {
    /** Installation to send `call_tool` requests to. */
    installation_id: string
    /** Human-readable server name. */
    name: string
    /** Stable lowercase identifier used to namespace tool names. */
    slug: string
    /** Callable tools on this server. */
    tools: AvailableToolApi[]
}

export interface AvailableToolsResponseApi {
    /** Connected servers the caller can reach. */
    servers: AvailableServerApi[]
}

/**
 * * `api_key` - api_key
 * * `oauth` - oauth
 */
export type InstallCustomAuthTypeEnumApi =
    (typeof InstallCustomAuthTypeEnumApi)[keyof typeof InstallCustomAuthTypeEnumApi]

export const InstallCustomAuthTypeEnumApi = {
    ApiKey: 'api_key',
    Oauth: 'oauth',
} as const

/**
 * * `posthog` - posthog
 * * `posthog-code` - posthog-code
 */
export type InstallSourceEnumApi = (typeof InstallSourceEnumApi)[keyof typeof InstallSourceEnumApi]

export const InstallSourceEnumApi = {
    Posthog: 'posthog',
    PosthogCode: 'posthog-code',
} as const

/**
 * * `personal` - personal
 * * `shared` - shared
 */
export type MCPInstallationScopeEnumApi = (typeof MCPInstallationScopeEnumApi)[keyof typeof MCPInstallationScopeEnumApi]

export const MCPInstallationScopeEnumApi = {
    Personal: 'personal',
    Shared: 'shared',
} as const

export interface InstallCustomApi {
    /** @maxLength 200 */
    name: string
    /**
     * URL of the MCP server to add or connect to. Send either url or gateway_server_id.
     * @maxLength 2048
     */
    url?: string
    /** ID of a server already registered in this project's gateway, to connect to it without its URL. Send either url or gateway_server_id. */
    gateway_server_id?: string
    auth_type: InstallCustomAuthTypeEnumApi
    api_key?: string
    description?: string
    client_id?: string
    client_secret?: string
    install_source?: InstallSourceEnumApi
    posthog_code_callback_url?: string
    /** 'personal' is per-user; 'shared' makes the credential available to project members. PostHog agents get access to the connection automatically; see agent_scope.
     *
     * * `personal` - personal
     * * `shared` - shared */
    scope?: MCPInstallationScopeEnumApi
    /** Whether the server starts enabled for the whole team. Non-default values are admin-only. */
    team_enabled?: boolean
    /** How far the automatic agent grants for this connection reach. 'personal' (the default) lets PostHog agents use it only on runs for you; 'team' lets every agent run in the project use it. Grants are created when the caller may manage agent access: project admins always, members when team settings allow it. Sending a value without that permission is rejected.
     *
     * * `personal` - Personal
     * * `team` - Team */
    agent_scope?: MCPAgentGrantScopeEnumApi
    /** In-app path to land back on after the OAuth round-trip. Must be a same-app relative path. */
    return_path?: string
}

export interface OAuthRedirectResponseApi {
    redirect_url: string
}

export interface InstallTemplateApi {
    template_id: string
    api_key?: string
    install_source?: InstallSourceEnumApi
    posthog_code_callback_url?: string
    /** 'personal' is per-user; 'shared' makes the credential available to project members. PostHog agents get access to the connection automatically; see agent_scope.
     *
     * * `personal` - personal
     * * `shared` - shared */
    scope?: MCPInstallationScopeEnumApi
    /** Whether the server starts enabled for the whole team. Non-default values are admin-only. */
    team_enabled?: boolean
    /** How far the automatic agent grants for this connection reach. 'personal' (the default) lets PostHog agents use it only on runs for you; 'team' lets every agent run in the project use it. Grants are created when the caller may manage agent access: project admins always, members when team settings allow it. Sending a value without that permission is rejected.
     *
     * * `personal` - Personal
     * * `team` - Team */
    agent_scope?: MCPAgentGrantScopeEnumApi
    /** In-app path to land back on after the OAuth round-trip. Must be a same-app relative path. */
    return_path?: string
}

export interface MCPServerTemplateApi {
    readonly id: string
    /** @maxLength 200 */
    name: string
    /** @maxLength 2048 */
    url: string
    docs_url?: string
    description?: string
    auth_type?: MCPAuthTypeEnumApi
    /** Deprecated: use icon_domain instead. Lowercase key for clients that still render bundled icon assets. */
    readonly icon_key: string
    /** The vendor's brand domain (e.g. 'linear.app'), resolved to an icon at render time via the logo.dev proxy endpoint. Empty when no brand icon is known. */
    readonly icon_domain: string
    category?: MCPServerCategoryEnumApi
}

export interface PaginatedMCPServerTemplateListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MCPServerTemplateApi[]
}

export type McpGatewayAuditListParams = {
    /**
     * Only calls made by this service account.
     */
    actor_service_account_id?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * all, agents (agent calls only), approvals (approved or pending), or blocked.
     *
     * * `all` - all
     * * `agents` - agents
     * * `approvals` - approvals
     * * `blocked` - blocked
     * @minLength 1
     */
    quick_filter?: McpGatewayAuditListQuickFilter
}

export type McpGatewayAuditListQuickFilter =
    (typeof McpGatewayAuditListQuickFilter)[keyof typeof McpGatewayAuditListQuickFilter]

export const McpGatewayAuditListQuickFilter = {
    All: 'all',
    Agents: 'agents',
    Approvals: 'approvals',
    Blocked: 'blocked',
} as const

export type McpGatewayAuditCountsRetrieveParams = {
    /**
     * Only count calls made by this service account.
     */
    actor_service_account_id?: string
}

export type McpGatewayMembersListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpGatewayRulesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpGatewayServersListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpGatewayServersToolsRetrieveParams = {
    /**
     * Agent scope target. Required when scope_type is agent.
     */
    scope_service_account_id?: string
    /**
     * Which scope to resolve: the team default, one member, or one agent.
     *
     * * `team` - Team default
     * * `member` - Member
     * * `agent` - Agent
     * @minLength 1
     */
    scope_type?: McpGatewayServersToolsRetrieveScopeType
    /**
     * Member scope target. Defaults to the requesting user.
     */
    scope_user_id?: number
}

export type McpGatewayServersToolsRetrieveScopeType =
    (typeof McpGatewayServersToolsRetrieveScopeType)[keyof typeof McpGatewayServersToolsRetrieveScopeType]

export const McpGatewayServersToolsRetrieveScopeType = {
    Team: 'team',
    Member: 'member',
    Agent: 'agent',
} as const

export type McpGatewayServiceAccountsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpServerInstallationsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type McpServerInstallationsAuthorizeRetrieveParams = {
    /**
     * * `posthog` - posthog
     * * `posthog-code` - posthog-code
     * @minLength 1
     */
    install_source?: McpServerInstallationsAuthorizeRetrieveInstallSource
    installation_id?: string
    posthog_code_callback_url?: string
    /**
     * In-app path to land back on after the OAuth round-trip. Must be a same-app relative path.
     */
    return_path?: string
    template_id?: string
}

export type McpServerInstallationsAuthorizeRetrieveInstallSource =
    (typeof McpServerInstallationsAuthorizeRetrieveInstallSource)[keyof typeof McpServerInstallationsAuthorizeRetrieveInstallSource]

export const McpServerInstallationsAuthorizeRetrieveInstallSource = {
    Posthog: 'posthog',
    PosthogCode: 'posthog-code',
} as const

export type McpServersListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}
