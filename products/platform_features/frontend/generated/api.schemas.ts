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
 * * `1` - member
 * * `8` - administrator
 * * `15` - owner
 */
export type OrganizationMembershipLevelEnumApi =
    (typeof OrganizationMembershipLevelEnumApi)[keyof typeof OrganizationMembershipLevelEnumApi]

export const OrganizationMembershipLevelEnumApi = {
    Number1: 1,
    Number8: 8,
    Number15: 15,
} as const

/**
 * * `0` - none
 * * `3` - config
 * * `6` - install
 * * `9` - root
 */
export type OrganizationPluginsAccessLevelEnumApi =
    (typeof OrganizationPluginsAccessLevelEnumApi)[keyof typeof OrganizationPluginsAccessLevelEnumApi]

export const OrganizationPluginsAccessLevelEnumApi = {
    Number0: 0,
    Number3: 3,
    Number6: 6,
    Number9: 9,
} as const

/**
 * Serializer for `Team` model with minimal attributes to speeed up loading and transfer times.
 * Also used for nested serializers.
 */
export interface OrganizationTeamBasicApi {
    readonly id: number
    readonly uuid: string
    readonly organization: string
    /**
     * @minimum -2147483648
     * @maximum 2147483647
     */
    readonly project_id: number
    readonly api_token: string
    readonly name: string
    readonly completed_snippet_onboarding: boolean
    readonly has_completed_onboarding_for: unknown
    readonly ingested_event: boolean
    readonly is_demo: boolean
    readonly timezone: string
    readonly access_control: boolean
    /**
     * The project group shown in the organization project switcher, or null if it has no group.
     * @nullable
     */
    readonly project_group: string | null
}

export interface OrganizationMemberNoticeActionApi {
    /**
     * Text on the button shown next to the notice.
     * @maxLength 40
     */
    label: string
    /**
     * Link the button opens in a new tab. Must use http or https.
     * @maxLength 2000
     */
    url: string
}

export interface OrganizationMemberNoticeApi {
    /**
     * HTML shown in the banner. Supports formatting tags and links (<b>, <strong>, <i>, <em>, <u>, <s>, <code>, <br>, <p>, <span>, <ul>, <ol>, <li>, <a href>). Other tags, styles and scripts are removed.
     * @maxLength 1000
     */
    message: string
    /** Optional link button shown on the right of the banner. */
    action?: OrganizationMemberNoticeActionApi | null
}

export interface OrganizationExternalProjectLinkApi {
    readonly id: string
    /** Name shown for the project in the project switcher. */
    readonly name: string
    /** Full URL of the project on the other PostHog instance. */
    readonly url: string
}

export type OrganizationApiProjectsItem = { [key: string]: unknown }

export type OrganizationApiMetadata = { [key: string]: string }

export interface OrganizationApi {
    readonly id: string
    /**
     * Name of the organization.
     * @maxLength 64
     */
    name: string
    /** @pattern ^[-a-zA-Z0-9_]+$ */
    readonly slug: string
    /** @nullable */
    logo_media_id?: string | null
    readonly created_at: string
    readonly updated_at: string
    readonly membership_level: OrganizationMembershipLevelEnumApi
    /**
     * When the requesting user joined this organization. Null if the user is not a member.
     * @nullable
     */
    readonly membership_joined_at: string | null
    readonly plugins_access_level: OrganizationPluginsAccessLevelEnumApi
    readonly teams: readonly OrganizationTeamBasicApi[]
    readonly projects: readonly OrganizationApiProjectsItem[]
    /** @nullable */
    readonly available_product_features: readonly unknown[] | null
    /** Legacy field; member-join emails are controlled per user in account notification settings. */
    readonly is_member_join_email_enabled: boolean
    readonly metadata: OrganizationApiMetadata
    /** @nullable */
    readonly customer_id: string | null
    /** @nullable */
    enforce_2fa?: boolean | null
    /**
     * When True, logins, signups, and invites for this organization are restricted to email addresses on its verified domains.
     * @nullable
     */
    enforce_verified_domains?: boolean | null
    /** @nullable */
    members_can_invite?: boolean | null
    /**
     * When True, organization members (below admin) are allowed to create new projects. Admins and owners can always create projects.
     * @nullable
     */
    members_can_create_projects?: boolean | null
    members_can_use_personal_api_keys?: boolean
    /** When False, members (below admin) only see themselves in the members list and only project members in access control. */
    members_can_see_org_members?: boolean
    allow_publicly_shared_resources?: boolean
    /**
     * When True, requests through the PostHog MCP server can read but not change this organization's data.
     * @nullable
     */
    read_only_mcp_access?: boolean | null
    /** Notice shown in a banner to every member of the organization. Set to null to remove it. */
    member_notice?: OrganizationMemberNoticeApi | null
    readonly member_count: number
    /**
     * Number of active human members, excluding service accounts and internal bots.
     * @nullable
     */
    readonly human_member_count: number | null
    /** @nullable */
    is_ai_data_processing_approved?: boolean | null
    /**
     * When True, AI data processing cannot be turned on through the UI or API, and members cannot ask admins to turn it on. Set at the organization's request.
     * @nullable
     */
    readonly is_ai_data_processing_locked: boolean | null
    /**
     * When True, this organization allows its data to be used to train PostHog AI models.
     * @nullable
     */
    is_ai_training_opted_in?: boolean | null
    /**
     * When True, the AI training opt-out setting cannot be modified through the UI or API.
     * @nullable
     */
    readonly is_ai_training_locked: boolean | null
    /**
     * When True, in-app callouts inviting members to enable AI training are shown.
     * @nullable
     */
    readonly is_ai_training_cta_shown: boolean | null
    /** Whether the organization has a countersigned Business Associate Agreement on file. When true, AI training stays opted out and cannot be changed. */
    readonly has_signed_baa: boolean
    /** Default setting for 'Discard client IP data' for new projects in this organization. */
    default_anonymize_ips?: boolean
    /**
     * ID of the role to automatically assign to new members joining the organization
     * @nullable
     */
    default_role_id?: string | null
    /**
     * Set this to 'No' to temporarily disable an organization.
     * @nullable
     */
    readonly is_active: boolean | null
    /**
     * (optional) reason for why the organization has been de-activated. This will be displayed to users on the web app.
     * @nullable
     */
    readonly is_not_active_reason: string | null
    /**
     * Set to True when org deletion has been initiated. Blocks all UI access until the async task completes.
     * @nullable
     */
    readonly is_pending_deletion: boolean | null
    /**
     * When True, access controls resolve with the most specific matching rule. When False, the legacy resolution order applies.
     * @nullable
     */
    readonly uses_most_specific_access_resolution: boolean | null
    /**
     * IP addresses and CIDR blocks allowed to access this organization. Empty means every IP is allowed.
     * @maxItems 100
     * @items.maxLength 64
     */
    ip_restrictions?: string[]
    /** When False, the IP allowlist is kept but not enforced. */
    ip_restrictions_enabled?: boolean
    /**
     * A warning when the current request's IP address is not in the saved allowlist.
     * @nullable
     */
    readonly ip_restrictions_warning: string | null
    /** Projects on other PostHog instances, such as another cloud region, shown in the project switcher. Set by PostHog staff. */
    readonly external_project_links: readonly OrganizationExternalProjectLinkApi[]
}

export interface PaginatedOrganizationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: OrganizationApi[]
}

export type PatchedOrganizationApiProjectsItem = { [key: string]: unknown }

export type PatchedOrganizationApiMetadata = { [key: string]: string }

export interface PatchedOrganizationApi {
    readonly id?: string
    /**
     * Name of the organization.
     * @maxLength 64
     */
    name?: string
    /** @pattern ^[-a-zA-Z0-9_]+$ */
    readonly slug?: string
    /** @nullable */
    logo_media_id?: string | null
    readonly created_at?: string
    readonly updated_at?: string
    readonly membership_level?: OrganizationMembershipLevelEnumApi
    /**
     * When the requesting user joined this organization. Null if the user is not a member.
     * @nullable
     */
    readonly membership_joined_at?: string | null
    readonly plugins_access_level?: OrganizationPluginsAccessLevelEnumApi
    readonly teams?: readonly OrganizationTeamBasicApi[]
    readonly projects?: readonly PatchedOrganizationApiProjectsItem[]
    /** @nullable */
    readonly available_product_features?: readonly unknown[] | null
    /** Legacy field; member-join emails are controlled per user in account notification settings. */
    readonly is_member_join_email_enabled?: boolean
    readonly metadata?: PatchedOrganizationApiMetadata
    /** @nullable */
    readonly customer_id?: string | null
    /** @nullable */
    enforce_2fa?: boolean | null
    /**
     * When True, logins, signups, and invites for this organization are restricted to email addresses on its verified domains.
     * @nullable
     */
    enforce_verified_domains?: boolean | null
    /** @nullable */
    members_can_invite?: boolean | null
    /**
     * When True, organization members (below admin) are allowed to create new projects. Admins and owners can always create projects.
     * @nullable
     */
    members_can_create_projects?: boolean | null
    members_can_use_personal_api_keys?: boolean
    /** When False, members (below admin) only see themselves in the members list and only project members in access control. */
    members_can_see_org_members?: boolean
    allow_publicly_shared_resources?: boolean
    /**
     * When True, requests through the PostHog MCP server can read but not change this organization's data.
     * @nullable
     */
    read_only_mcp_access?: boolean | null
    /** Notice shown in a banner to every member of the organization. Set to null to remove it. */
    member_notice?: OrganizationMemberNoticeApi | null
    readonly member_count?: number
    /**
     * Number of active human members, excluding service accounts and internal bots.
     * @nullable
     */
    readonly human_member_count?: number | null
    /** @nullable */
    is_ai_data_processing_approved?: boolean | null
    /**
     * When True, AI data processing cannot be turned on through the UI or API, and members cannot ask admins to turn it on. Set at the organization's request.
     * @nullable
     */
    readonly is_ai_data_processing_locked?: boolean | null
    /**
     * When True, this organization allows its data to be used to train PostHog AI models.
     * @nullable
     */
    is_ai_training_opted_in?: boolean | null
    /**
     * When True, the AI training opt-out setting cannot be modified through the UI or API.
     * @nullable
     */
    readonly is_ai_training_locked?: boolean | null
    /**
     * When True, in-app callouts inviting members to enable AI training are shown.
     * @nullable
     */
    readonly is_ai_training_cta_shown?: boolean | null
    /** Whether the organization has a countersigned Business Associate Agreement on file. When true, AI training stays opted out and cannot be changed. */
    readonly has_signed_baa?: boolean
    /** Default setting for 'Discard client IP data' for new projects in this organization. */
    default_anonymize_ips?: boolean
    /**
     * ID of the role to automatically assign to new members joining the organization
     * @nullable
     */
    default_role_id?: string | null
    /**
     * Set this to 'No' to temporarily disable an organization.
     * @nullable
     */
    readonly is_active?: boolean | null
    /**
     * (optional) reason for why the organization has been de-activated. This will be displayed to users on the web app.
     * @nullable
     */
    readonly is_not_active_reason?: string | null
    /**
     * Set to True when org deletion has been initiated. Blocks all UI access until the async task completes.
     * @nullable
     */
    readonly is_pending_deletion?: boolean | null
    /**
     * When True, access controls resolve with the most specific matching rule. When False, the legacy resolution order applies.
     * @nullable
     */
    readonly uses_most_specific_access_resolution?: boolean | null
    /**
     * IP addresses and CIDR blocks allowed to access this organization. Empty means every IP is allowed.
     * @maxItems 100
     * @items.maxLength 64
     */
    ip_restrictions?: string[]
    /** When False, the IP allowlist is kept but not enforced. */
    ip_restrictions_enabled?: boolean
    /**
     * A warning when the current request's IP address is not in the saved allowlist.
     * @nullable
     */
    readonly ip_restrictions_warning?: string | null
    /** Projects on other PostHog instances, such as another cloud region, shown in the project switcher. Set by PostHog staff. */
    readonly external_project_links?: readonly OrganizationExternalProjectLinkApi[]
}

export interface OrganizationRemoveBlockedMembersResponseApi {
    /** Whether verified-domain enforcement was turned on. */
    success: boolean
    /** How many members with an email outside the verified domains were removed from the organization. Owners are never removed. */
    removed_members: number
}

export interface OrganizationAIAccessRequestResponseApi {
    /** Whether the access request was accepted and the organization admins were notified. */
    success: boolean
}

/**
 * * `never` - never
 * * `live` - live
 * * `stale` - stale
 */
export type FreshnessEnumApi = (typeof FreshnessEnumApi)[keyof typeof FreshnessEnumApi]

export const FreshnessEnumApi = {
    Never: 'never',
    Live: 'live',
    Stale: 'stale',
} as const

export interface DataFreshnessSourceApi {
    /** The product this timestamp is about, as a `ProductKey` (e.g. `session_replay`, `logs`). Not an enum: products declare their own data sources, so the set grows without an API change. */
    data_source: string
    /** When data of this kind last reached the project. Only sources with data inside the lookback window are listed. */
    last_data_at: string
}

export interface DataFreshnessProjectApi {
    /** ID of the project this freshness verdict is for. */
    team_id: number
    /** `live` if data of any kind arrived within `quiet_after_days`, `stale` if none did, `never` if the project has never ingested anything at all.
     *
     * * `never` - never
     * * `live` - live
     * * `stale` - stale */
    freshness: FreshnessEnumApi
    /**
     * When data of any kind last reached the project, or null if nothing arrived within the lookback window.
     * @nullable
     */
    last_data_at: string | null
    /** Per-source breakdown, most recently active first. */
    sources: DataFreshnessSourceApi[]
}

export interface OrganizationDataFreshnessApi {
    /** One entry per project the requesting user can see. */
    results: DataFreshnessProjectApi[]
    /** How many days back the check looks. Data older than this is not visible to the check. */
    lookback_days: number
    /** How many days without data make a project or source count as quiet. */
    quiet_after_days: number
}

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

export type SearchMatchTypeEnumApi = (typeof SearchMatchTypeEnumApi)[keyof typeof SearchMatchTypeEnumApi]

export const SearchMatchTypeEnumApi = {
    Exact: 'exact',
    Similar: 'similar',
} as const

export interface OrganizationMemberApi {
    readonly id: string
    readonly user: UserBasicApi
    level?: OrganizationMembershipLevelEnumApi
    readonly joined_at: string
    readonly updated_at: string
    readonly is_2fa_enabled: boolean
    readonly has_social_auth: boolean
    readonly last_login: string
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`. */
    readonly search_match_type: SearchMatchTypeEnumApi | null
}

export interface PaginatedOrganizationMemberListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: OrganizationMemberApi[]
}

export interface PatchedOrganizationMemberApi {
    readonly id?: string
    readonly user?: UserBasicApi
    level?: OrganizationMembershipLevelEnumApi
    readonly joined_at?: string
    readonly updated_at?: string
    readonly is_2fa_enabled?: boolean
    readonly has_social_auth?: boolean
    readonly last_login?: string
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`. */
    readonly search_match_type?: SearchMatchTypeEnumApi | null
}

export interface OrganizationMemberGithubLoginApi {
    /**
     * The member's GitHub username (login), resolved from their linked GitHub integration or OAuth identity. Null when the member has no GitHub identity linked.
     * @nullable
     */
    github_login: string | null
}

/**
 * * `dashboard` - Dashboard
 * * `insight` - Insight
 * * `notebook` - Notebook
 * * `recording` - Session recording
 * * `subscription` - Subscription
 * * `alert` - Alert
 * * `mcp_shared_connection` - Shared MCP connection
 * * `mcp_agent_grant` - MCP connection shared with an agent
 */
export type MemberOffboardingResourceKindEnumApi =
    (typeof MemberOffboardingResourceKindEnumApi)[keyof typeof MemberOffboardingResourceKindEnumApi]

export const MemberOffboardingResourceKindEnumApi = {
    Dashboard: 'dashboard',
    Insight: 'insight',
    Notebook: 'notebook',
    Recording: 'recording',
    Subscription: 'subscription',
    Alert: 'alert',
    McpSharedConnection: 'mcp_shared_connection',
    McpAgentGrant: 'mcp_agent_grant',
} as const

export interface MemberOffboardingResourceApi {
    /** Opaque identifier used to update this resource during offboarding. */
    id: string
    /** Identifier accepted by the resource’s own API. */
    resource_id: string
    /** The kind of public object, automated delivery, or MCP connection others rely on.
     *
     * * `dashboard` - Dashboard
     * * `insight` - Insight
     * * `notebook` - Notebook
     * * `recording` - Session recording
     * * `subscription` - Subscription
     * * `alert` - Alert
     * * `mcp_shared_connection` - Shared MCP connection
     * * `mcp_agent_grant` - MCP connection shared with an agent */
    kind: MemberOffboardingResourceKindEnumApi
    /** The resource's display name. */
    name: string
    /** Project containing the resource. */
    team_id: number
    /** Name of the project containing the resource. */
    project_name: string
    /**
     * When the subscription was created, if applicable.
     * @nullable
     */
    created_at: string | null
    /**
     * Subscription delivery channel: email, slack, or teams.
     * @nullable
     */
    destination_type?: string | null
    /**
     * Subscription recipients, Slack channels, or safe webhook host.
     * @nullable
     */
    destination?: string | null
    /**
     * Name of the agent that uses this MCP connection. Set only for MCP agent grants.
     * @nullable
     */
    agent_name?: string | null
    /**
     * URL of the MCP server. Set only for MCP connections.
     * @nullable
     */
    server_url?: string | null
    /**
     * Brand domain for the MCP server's logo. Empty for custom servers. Set only for MCP connections.
     * @nullable
     */
    icon_domain?: string | null
    /** Whether all active public links require a password. */
    password_protected: boolean
    /**
     * Project-scoped path to open the resource in PostHog.
     * @nullable
     */
    url: string | null
}

export interface MemberScopedApiKeyApi {
    /** The key's label. */
    name: string
    /**
     * When the key was last used. Null when it has never been used.
     * @nullable
     */
    last_used_at: string | null
}

export interface MemberScopedApiKeysApi {
    /** Whether the member has personal API keys that can reach this organization. */
    has_keys: boolean
    /** Whether any of those keys was used in the last 7 days. */
    has_keys_active_last_week: boolean
    /** The member's personal API keys that are scoped to this organization, one of its projects, or everything. */
    keys: MemberScopedApiKeyApi[]
}

export interface OrganizationPersonalAPIKeyOwnerApi {
    /** First name of the key's owner. */
    readonly first_name: string
    /** Last name of the key's owner. */
    readonly last_name: string
    /** Email address of the key's owner. */
    readonly email: string
}

export interface OrganizationPersonalAPIKeyProjectScopeApi {
    /** Project (team) ID the key is scoped to. */
    id: number
    /** Name of the project the key is scoped to. */
    name: string
}

export interface OrganizationPersonalAPIKeyAccessScopeApi {
    /** Breadth of access: 'all' (every project the owner can reach), 'organization' (this whole organization), or 'projects' (specific projects listed under 'projects'). */
    type: string
    /** Projects within this organization the key is scoped to, present only when type is 'projects'. */
    projects?: OrganizationPersonalAPIKeyProjectScopeApi[]
}

export interface OrganizationPersonalAPIKeyApi {
    /** Unique ID of the key. */
    readonly id: string
    /** The organization member who owns this key. */
    readonly owner: OrganizationPersonalAPIKeyOwnerApi
    /** Masked, display-safe hint of the key value (e.g. 'phx_***1234'). Not the secret. The owner sees the same masked value in their own settings, so it can be used to identify a key. */
    readonly mask_value: string
    /** API scopes granted to the key, e.g. 'insight:read'. A single '*' means full access. */
    readonly scopes: readonly string[]
    /** Where the key's scopes apply within this organization. */
    readonly access_scope: OrganizationPersonalAPIKeyAccessScopeApi
    /** Whether the key also works in at least one other organization its owner belongs to. */
    readonly reaches_other_organizations: boolean
    /**
     * When the key was last used to authenticate, if ever.
     * @nullable
     */
    readonly last_used_at: string | null
    /** When the key was created. */
    readonly created_at: string
}

export interface PaginatedOrganizationPersonalAPIKeyListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: OrganizationPersonalAPIKeyApi[]
}

/**
 * * `rolled` - Rolled
 * * `deleted` - Deleted
 */
export type KeyActionOutcomeEnumApi = (typeof KeyActionOutcomeEnumApi)[keyof typeof KeyActionOutcomeEnumApi]

export const KeyActionOutcomeEnumApi = {
    Rolled: 'rolled',
    Deleted: 'deleted',
} as const

export interface OrganizationPersonalAPIKeyActionResultApi {
    /** What happened to the key. 'rolled': the key has a new secret that nobody sees, and the old secret no longer works anywhere. 'deleted': the key no longer exists and cannot be used in any organization.
     *
     * * `rolled` - Rolled
     * * `deleted` - Deleted */
    outcome: KeyActionOutcomeEnumApi
}

export interface OrganizationPersonalAPIKeyBulkActionResultApi {
    /** Number of keys that got a new secret that nobody sees. Their old secrets no longer work anywhere. */
    rolled: number
    /** Number of keys that no longer exist. */
    deleted: number
    /** Number of keys left unchanged because they were rolled at or after 'skip_rolled_since'. */
    skipped: number
    /** Number of keys that an error left unchanged. Run the action again to change them. */
    failed: number
    /** When the roll of all keys started. A retry returns the 'skip_rolled_since' it was given. */
    started_at: string
}

export interface OrganizationPersonalAPIKeyRollAllRequestApi {
    /**
     * Leave keys alone that were rolled at or after this time. To retry a roll of all keys without rolling its keys again, pass the 'started_at' that the earlier attempt returned.
     * @nullable
     */
    skip_rolled_since?: string | null
}

/**
 * * `waiting` - Waiting
 * * `issuing` - Issuing
 * * `valid` - Valid
 * * `warning` - Warning
 * * `erroring` - Erroring
 * * `deleting` - Deleting
 * * `timed_out` - Timed Out
 */
export type ProxyRecordStatusEnumApi = (typeof ProxyRecordStatusEnumApi)[keyof typeof ProxyRecordStatusEnumApi]

export const ProxyRecordStatusEnumApi = {
    Waiting: 'waiting',
    Issuing: 'issuing',
    Valid: 'valid',
    Warning: 'warning',
    Erroring: 'erroring',
    Deleting: 'deleting',
    TimedOut: 'timed_out',
} as const

export interface ProxyRecordApi {
    /** Unique identifier for the proxy record. */
    readonly id: string
    /** The custom domain to proxy through, e.g. 'e.example.com'. Must be a valid subdomain you control. */
    domain: string
    /** The CNAME target to add as a DNS record for your domain. Point your domain's CNAME to this value. */
    readonly target_cname: string
    /**
     * HTTPS URL that requests to the proxy domain root redirect to, or null when disabled.
     * @nullable
     */
    readonly root_redirect_url: string | null
    /** Whether this managed proxy supports a redirect from its root URL. */
    readonly root_redirect_supported: boolean
    /** Current provisioning status. Values: waiting (DNS verification pending), issuing (SSL certificate being issued), valid (proxy is live and working), warning (proxy has issues but is operational), erroring (proxy setup failed), deleting (removal in progress), timed_out (DNS verification timed out).
     *
     * * `waiting` - Waiting
     * * `issuing` - Issuing
     * * `valid` - Valid
     * * `warning` - Warning
     * * `erroring` - Erroring
     * * `deleting` - Deleting
     * * `timed_out` - Timed Out */
    readonly status: ProxyRecordStatusEnumApi
    /**
     * Human-readable status message with details about errors or warnings, if any.
     * @nullable
     */
    readonly message: string | null
    /** When this proxy record was created. */
    readonly created_at: string
    /** When this proxy record was last updated. */
    readonly updated_at: string
    /** ID of the user who created this proxy record. */
    readonly created_by: number
}

export interface ProxyRecordListResponseApi {
    results: ProxyRecordApi[]
    /** Maximum number of proxy records allowed for this organization's current plan. */
    max_proxy_records: number
}

export interface PatchedProxyRecordUpdateApi {
    /** HTTPS URL that requests to the proxy domain root redirect to, or null to disable the redirect. The URL must use the same registrable domain as the managed proxy. */
    root_redirect_url?: string | null
}

/**
 * * `healthy` - healthy
 * * `warn` - warn
 * * `fail` - fail
 */
export type DiagnosticReportSummaryStatusEnumApi =
    (typeof DiagnosticReportSummaryStatusEnumApi)[keyof typeof DiagnosticReportSummaryStatusEnumApi]

export const DiagnosticReportSummaryStatusEnumApi = {
    Healthy: 'healthy',
    Warn: 'warn',
    Fail: 'fail',
} as const

export interface DiagnosticReportSummaryApi {
    /** Overall outcome: healthy if the proxy is serving requests, warn for non-blocking issues, fail otherwise.
     *
     * * `healthy` - healthy
     * * `warn` - warn
     * * `fail` - fail */
    status: DiagnosticReportSummaryStatusEnumApi
    /**
     * Check id of the most actionable failure, if any. Null when status is healthy.
     * @nullable
     */
    primary_issue: string | null
    /**
     * One-sentence next action the customer should take. Null when nothing's wrong.
     * @nullable
     */
    next_action: string | null
}

/**
 * * `passed` - passed
 * * `warned` - warned
 * * `failed` - failed
 * * `skipped` - skipped
 */
export type DiagnosticCheckResultStatusEnumApi =
    (typeof DiagnosticCheckResultStatusEnumApi)[keyof typeof DiagnosticCheckResultStatusEnumApi]

export const DiagnosticCheckResultStatusEnumApi = {
    Passed: 'passed',
    Warned: 'warned',
    Failed: 'failed',
    Skipped: 'skipped',
} as const

/**
 * * `dns` - dns
 * * `config` - config
 * * `wait` - wait
 * * `retry` - retry
 */
export type DiagnosticRemediationTypeEnumApi =
    (typeof DiagnosticRemediationTypeEnumApi)[keyof typeof DiagnosticRemediationTypeEnumApi]

export const DiagnosticRemediationTypeEnumApi = {
    Dns: 'dns',
    Config: 'config',
    Wait: 'wait',
    Retry: 'retry',
} as const

export interface DiagnosticDnsRecordApi {
    /** DNS record name (the hostname the record is set on). */
    name: string
    /** DNS record type, e.g. CNAME, CAA, A. */
    type: string
    /** DNS record value to set. */
    value: string
}

export interface DiagnosticRemediationApi {
    /** Category of fix. dns: customer must change DNS records. config: customer must adjust their server config (e.g. allow port 80). wait: no action — the system will resolve on its own. retry: hit Retry.
     *
     * * `dns` - dns
     * * `config` - config
     * * `wait` - wait
     * * `retry` - retry */
    type: DiagnosticRemediationTypeEnumApi
    /** One-line, action-oriented summary of what to do. */
    summary: string
    /** DNS records the customer should add (empty when remediation is not DNS-based). */
    records: DiagnosticDnsRecordApi[]
}

export interface DiagnosticCheckResultApi {
    /** Stable identifier for the check (e.g. cname, cloudflare, caa, http_challenge, live_event, capture_v1, cert_expiry). */
    id: string
    /** Human-readable check name. */
    name: string
    /** passed: ok. warned: degraded but not blocking. failed: blocking. skipped: not run for this state.
     *
     * * `passed` - passed
     * * `warned` - warned
     * * `failed` - failed
     * * `skipped` - skipped */
    status: DiagnosticCheckResultStatusEnumApi
    /** Customer-facing explanation of the check's outcome. */
    detail: string
    /** Concrete remediation steps when the check failed; null when there's nothing actionable. */
    remediation?: DiagnosticRemediationApi | null
}

export interface DiagnosticReportApi {
    /** When this diagnostic report was generated (UTC). */
    ran_at: string
    /** Top-level outcome and recommended next action. */
    summary: DiagnosticReportSummaryApi
    /** Per-check results in execution order. */
    checks: DiagnosticCheckResultApi[]
}

export type RoleApiMembersItem = { [key: string]: unknown }

export interface RoleApi {
    readonly id: string
    /** @maxLength 200 */
    name: string
    readonly created_at: string
    readonly created_by: UserBasicApi
    /** Members assigned to this role */
    readonly members: readonly RoleApiMembersItem[]
    readonly is_default: boolean
}

export interface PaginatedRoleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: RoleApi[]
}

export type PatchedRoleApiMembersItem = { [key: string]: unknown }

export interface PatchedRoleApi {
    readonly id?: string
    /** @maxLength 200 */
    name?: string
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    /** Members assigned to this role */
    readonly members?: readonly PatchedRoleApiMembersItem[]
    readonly is_default?: boolean
}

export interface RoleMembershipApi {
    readonly id: string
    readonly role_id: string
    readonly organization_member: OrganizationMemberApi
    readonly user: UserBasicApi
    readonly joined_at: string
    readonly updated_at: string
    user_uuid: string
}

export interface PaginatedRoleMembershipListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: RoleMembershipApi[]
}

export interface _WelcomeInviterApi {
    name: string
    email: string
}

/**
 * * `today` - today
 * * `this_week` - this_week
 * * `inactive` - inactive
 * * `never` - never
 */
export type LastActiveEnumApi = (typeof LastActiveEnumApi)[keyof typeof LastActiveEnumApi]

export const LastActiveEnumApi = {
    Today: 'today',
    ThisWeek: 'this_week',
    Inactive: 'inactive',
    Never: 'never',
} as const

export interface _WelcomeTeamMemberApi {
    name: string
    email: string
    /** @nullable */
    avatar: string | null
    role: string
    last_active: LastActiveEnumApi
}

export interface _WelcomeRecentActivityApi {
    /** Scope.activity pair, e.g. 'Insight.created'. */
    type: string
    actor_name: string
    entity_name: string
    /** @nullable */
    entity_url: string | null
    timestamp: string
}

export interface _WelcomePopularDashboardApi {
    id: number
    name: string
    description: string
    team_id: number
    url: string
}

export interface _WelcomeSuggestedStepApi {
    label: string
    href: string
    reason: string
    docs_href?: string
    product_key?: string
}

export interface WelcomeResponseApi {
    organization_name: string
    inviter: _WelcomeInviterApi | null
    team_members: _WelcomeTeamMemberApi[]
    recent_activity: _WelcomeRecentActivityApi[]
    popular_dashboards: _WelcomePopularDashboardApi[]
    products_in_use: string[]
    suggested_next_steps: _WelcomeSuggestedStepApi[]
    is_organization_first_user: boolean
}

/**
 * * `session` - session
 * * `personal_api_key` - personal_api_key
 * * `oauth` - oauth
 * * `project_secret_key` - project_secret_key
 * * `id_jag` - id_jag
 * * `oidc_workload` - oidc_workload
 * * `internal_jwt` - internal_jwt
 * * `service_jwt` - service_jwt
 * * `internal_api_secret` - internal_api_secret
 * * `scim` - scim
 * * `vercel` - vercel
 * * `partner` - partner
 * * `sharing_access_token` - sharing_access_token
 * * `sharing_password` - sharing_password
 * * `widget_token` - widget_token
 * * `billing_service` - billing_service
 * * `gateway_agent` - gateway_agent
 * * `export_renderer` - export_renderer
 * * `webhook` - webhook
 * * `cross_region_signature` - cross_region_signature
 * * `unattributed` - unattributed
 * * `team_secret_token` - team_secret_token
 */
export type ActivityLogCredentialTypeEnumApi =
    (typeof ActivityLogCredentialTypeEnumApi)[keyof typeof ActivityLogCredentialTypeEnumApi]

export const ActivityLogCredentialTypeEnumApi = {
    Session: 'session',
    PersonalApiKey: 'personal_api_key',
    Oauth: 'oauth',
    ProjectSecretKey: 'project_secret_key',
    IdJag: 'id_jag',
    OidcWorkload: 'oidc_workload',
    InternalJwt: 'internal_jwt',
    ServiceJwt: 'service_jwt',
    InternalApiSecret: 'internal_api_secret',
    Scim: 'scim',
    Vercel: 'vercel',
    Partner: 'partner',
    SharingAccessToken: 'sharing_access_token',
    SharingPassword: 'sharing_password',
    WidgetToken: 'widget_token',
    BillingService: 'billing_service',
    GatewayAgent: 'gateway_agent',
    ExportRenderer: 'export_renderer',
    Webhook: 'webhook',
    CrossRegionSignature: 'cross_region_signature',
    Unattributed: 'unattributed',
    TeamSecretToken: 'team_secret_token',
} as const

export interface ActivityLogApi {
    readonly id: string
    user: UserBasicApi
    /** is the date of this log item newer than the user's bookmark */
    readonly unread: boolean
    /**
     * @minimum 0
     * @maximum 2147483647
     * @nullable
     */
    team_id?: number | null
    /** @nullable */
    organization_id?: string | null
    /** @nullable */
    was_impersonated?: boolean | null
    /** @nullable */
    is_system?: boolean | null
    /**
     * @maxLength 256
     * @nullable
     */
    client?: string | null
    /** @nullable */
    ip_address?: string | null
    /** Kind of credential that authenticated the request that made the change. 'unattributed' means the request recorded no credential. Null for changes made outside a request, such as background jobs, and for entries recorded before PostHog stored the credential.
     *
     * * `session` - session
     * * `personal_api_key` - personal_api_key
     * * `oauth` - oauth
     * * `project_secret_key` - project_secret_key
     * * `id_jag` - id_jag
     * * `oidc_workload` - oidc_workload
     * * `internal_jwt` - internal_jwt
     * * `service_jwt` - service_jwt
     * * `internal_api_secret` - internal_api_secret
     * * `scim` - scim
     * * `vercel` - vercel
     * * `partner` - partner
     * * `sharing_access_token` - sharing_access_token
     * * `sharing_password` - sharing_password
     * * `widget_token` - widget_token
     * * `billing_service` - billing_service
     * * `gateway_agent` - gateway_agent
     * * `export_renderer` - export_renderer
     * * `webhook` - webhook
     * * `cross_region_signature` - cross_region_signature
     * * `unattributed` - unattributed
     * * `team_secret_token` - team_secret_token */
    readonly credential_type: ActivityLogCredentialTypeEnumApi | null
    /**
     * Id of the credential that authenticated the change: the login session id for 'session', or the key id for 'personal_api_key' and 'project_secret_key'. Null for every other credential type and for impersonated changes.
     * @nullable
     */
    readonly credential_id: string | null
    /** @maxLength 79 */
    activity: string
    /**
     * @maxLength 72
     * @nullable
     */
    item_id?: string | null
    /** @maxLength 79 */
    scope: string
    detail?: unknown
    created_at?: string
}

export interface PaginatedActivityLogListApi {
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ActivityLogApi[]
    count?: number
}

/**
 * Discovered detail fields and their value distributions.
 */
export type AvailableFiltersResponseApiDetailFields = { [key: string]: unknown }

export type StaticFiltersApiUsersItem = { [key: string]: unknown }

export type StaticFiltersApiScopesItem = { [key: string]: unknown }

export type StaticFiltersApiActivitiesItem = { [key: string]: unknown }

export type StaticFiltersApiClientsItem = { [key: string]: unknown }

export interface StaticFiltersApi {
    /** Users who have logged activity. */
    users: StaticFiltersApiUsersItem[]
    /** Available activity scopes. */
    scopes: StaticFiltersApiScopesItem[]
    /** Available activity types. */
    activities: StaticFiltersApiActivitiesItem[]
    /** API clients that have generated activity (the x-posthog-client header, or 'scout:<skill_name>' for a scout run). */
    clients: StaticFiltersApiClientsItem[]
}

export interface AvailableFiltersResponseApi {
    /** Pre-computed filter options for scopes, activities, and users. */
    static_filters: StaticFiltersApi
    /** Discovered detail fields and their value distributions. */
    detail_fields: AvailableFiltersResponseApiDetailFields
}

export interface ApprovalPolicyApi {
    readonly id: string
    /** @maxLength 128 */
    action_key: string
    conditions?: unknown
    approver_config: unknown
    allow_self_approve?: boolean
    bypass_org_membership_levels?: unknown
    bypass_roles?: string[]
    /** Auto-expire change requests after this duration */
    expires_after?: string
    enabled?: boolean
    readonly created_by: UserBasicApi
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedApprovalPolicyListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ApprovalPolicyApi[]
}

export interface PatchedApprovalPolicyApi {
    readonly id?: string
    /** @maxLength 128 */
    action_key?: string
    conditions?: unknown
    approver_config?: unknown
    allow_self_approve?: boolean
    bypass_org_membership_levels?: unknown
    bypass_roles?: string[]
    /** Auto-expire change requests after this duration */
    expires_after?: string
    enabled?: boolean
    readonly created_by?: UserBasicApi
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
}

/**
 * * `valid` - Valid
 * * `invalid` - Invalid
 * * `stale` - Stale (resource changed)
 */
export type ValidationStatusEnumApi = (typeof ValidationStatusEnumApi)[keyof typeof ValidationStatusEnumApi]

export const ValidationStatusEnumApi = {
    Valid: 'valid',
    Invalid: 'invalid',
    Stale: 'stale',
} as const

/**
 * * `pending` - Pending
 * * `approved` - Approved (awaiting application)
 * * `applied` - Applied
 * * `rejected` - Rejected
 * * `expired` - Expired
 * * `failed` - Failed to apply
 */
export type ChangeRequestStateEnumApi = (typeof ChangeRequestStateEnumApi)[keyof typeof ChangeRequestStateEnumApi]

export const ChangeRequestStateEnumApi = {
    Pending: 'pending',
    Approved: 'approved',
    Applied: 'applied',
    Rejected: 'rejected',
    Expired: 'expired',
    Failed: 'failed',
} as const

export type ChangeRequestApiApprovalsItem = { [key: string]: unknown }

export interface ChangeRequestApi {
    readonly id: string
    readonly action_key: string
    readonly action_version: number
    readonly resource_type: string
    /** @nullable */
    readonly resource_id: string | null
    readonly intent: unknown
    readonly intent_display: unknown
    readonly policy_snapshot: unknown
    readonly validation_status: ValidationStatusEnumApi
    readonly validation_errors: unknown
    /** @nullable */
    readonly validated_at: string | null
    readonly state: ChangeRequestStateEnumApi
    readonly created_by: UserBasicApi
    readonly applied_by: UserBasicApi
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    readonly expires_at: string
    /** @nullable */
    readonly applied_at: string | null
    readonly apply_error: string
    readonly result_data: unknown
    readonly approvals: readonly ChangeRequestApiApprovalsItem[]
    /** Check if current user can approve this change request. */
    readonly can_approve: boolean
    readonly can_cancel: boolean
    /** Check if current user is the requester. */
    readonly is_requester: boolean
    /**
     * Get the current user's approval decision if they have voted.
     * @nullable
     */
    readonly user_decision: string | null
}

export interface PaginatedChangeRequestListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ChangeRequestApi[]
}

export interface ChangeRequestApproveApi {
    /** Optional note recorded with the approval vote explaining the decision. */
    reason?: string
}

export interface ChangeRequestDecisionResponseApi {
    /** The change request's resulting state after the vote (e.g. 'pending', 'approved', 'applied', 'rejected'). */
    status: string
    /** Human-readable summary of what happened. */
    message: string
    /** The change request after the vote was recorded. */
    change_request: ChangeRequestApi
    /** Present only when the vote reached quorum and the change was applied immediately: details of the affected resource (e.g. resource_id, resource_version). */
    result?: unknown
}

export interface ChangeRequestRejectApi {
    /** Reason for rejecting the change request. Required — recorded with the rejection vote and shown to the requester. */
    reason: string
}

export interface CommentSlackThreadRefApi {
    /** Slack channel ID this discussion is mirrored to. */
    channel_id: string
    /** Slack channel name resolved from Slack when the discussion was sent (no leading #). Empty for private channels and when unknown; may lag behind a rename in Slack. */
    channel_name: string
    /** Deep link that opens the mirrored Slack thread. */
    url: string
    /** Whether the requesting user can unlink this thread: it was linked from an existing Slack thread, and they linked it or are an organization admin. */
    can_unlink: boolean
    /**
     * When an existing Slack thread was linked to this discussion. Null when the discussion was sent to Slack from PostHog. The root comment's created_at is the Slack thread's start, not this.
     * @nullable
     */
    linked_at: string | null
}

export interface CommentApi {
    readonly id: string
    readonly created_by: UserBasicApi | null
    /** @maxLength 79 */
    scope?: string
    /** Metadata for the comment target, anchor, thread state, and owning task. */
    item_context?: unknown
    /** @nullable */
    deleted?: boolean | null
    mentions?: number[]
    slug?: string
    /** Whether this comment is an actionable task that can be marked complete. Tasks render with a checkbox in the UI and can be filtered as a separate kind. Cannot be set on replies (source_comment) or emoji reactions. Immutable after creation. */
    is_task?: boolean
    /** The user who marked this task complete. Null for open tasks and non-task comments. */
    readonly completed_by: UserBasicApi | null
    /** The Slack thread this comment's discussion is mirrored to, or null. Set only on a tracked thread-root comment; used to surface an 'Open in Slack' link and hide re-sending. */
    readonly slack_thread: CommentSlackThreadRefApi | null
    /** @nullable */
    content?: string | null
    rich_content?: unknown
    readonly version: number
    readonly created_at: string
    /**
     * @maxLength 72
     * @nullable
     */
    item_id?: string | null
    /**
     * ISO timestamp when the task was marked complete. Only meaningful when is_task is true. Read-only — toggled via the /complete and /reopen actions, not via PATCH.
     * @nullable
     */
    readonly completed_at: string | null
    /** @nullable */
    source_comment?: string | null
}

export interface PaginatedCommentListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: CommentApi[]
}

export interface CommentErrorApi {
    /** Human-readable explanation of what went wrong. */
    detail: string
    /** Stable machine-readable identifier for the failure. */
    error_type?: string
}

export interface PatchedCommentApi {
    readonly id?: string
    readonly created_by?: UserBasicApi | null
    /** @maxLength 79 */
    scope?: string
    /** Metadata for the comment target, anchor, thread state, and owning task. */
    item_context?: unknown
    /** @nullable */
    deleted?: boolean | null
    mentions?: number[]
    slug?: string
    /** Whether this comment is an actionable task that can be marked complete. Tasks render with a checkbox in the UI and can be filtered as a separate kind. Cannot be set on replies (source_comment) or emoji reactions. Immutable after creation. */
    is_task?: boolean
    /** The user who marked this task complete. Null for open tasks and non-task comments. */
    readonly completed_by?: UserBasicApi | null
    /** The Slack thread this comment's discussion is mirrored to, or null. Set only on a tracked thread-root comment; used to surface an 'Open in Slack' link and hide re-sending. */
    readonly slack_thread?: CommentSlackThreadRefApi | null
    /** @nullable */
    content?: string | null
    rich_content?: unknown
    readonly version?: number
    readonly created_at?: string
    /**
     * @maxLength 72
     * @nullable
     */
    item_id?: string | null
    /**
     * ISO timestamp when the task was marked complete. Only meaningful when is_task is true. Read-only — toggled via the /complete and /reopen actions, not via PATCH.
     * @nullable
     */
    readonly completed_at?: string | null
    /** @nullable */
    source_comment?: string | null
}

export interface SendCommentToSlackApi {
    /** ID of the Slack integration (kind='slack') whose bot posts the thread. */
    integration_id: number
    /**
     * Slack channel ID to create the mirrored thread in. The bot must be a member of the channel. The channel's display name is resolved server-side.
     * @maxLength 255
     */
    channel_id: string
}

export interface CommentSlackThreadApi {
    readonly id: string
    /** Resource type of the mirrored discussion (e.g. Insight). */
    readonly scope: string
    /**
     * ID of the resource the discussion is attached to.
     * @nullable
     */
    readonly item_id: string | null
    /** The thread-root comment whose replies mirror to the Slack thread. */
    readonly source_comment: string
    /** Slack integration used to post to and read from the thread. */
    readonly integration: number
    /** Slack channel the mirrored thread lives in. */
    readonly slack_channel_id: string
    /** Slack channel name resolved from Slack at send time (no leading #). Empty for private channels and when unknown. */
    readonly slack_channel_name: string
    /** Slack thread timestamp anchoring the mirrored thread. */
    readonly slack_thread_ts: string
    /**
     * Slack workspace ID, used to route inbound replies back.
     * @nullable
     */
    readonly slack_team_id: string | null
    readonly created_at: string
    /** User who mirrored the discussion. Null if since deleted. */
    readonly created_by: UserBasicApi | null
}

export interface LinkSlackThreadApi {
    /**
     * Resource type the discussion is attached to (e.g. Ticket).
     * @maxLength 79
     */
    scope: string
    /**
     * ID of the resource the discussion is attached to.
     * @maxLength 72
     */
    item_id: string
    /** ID of the Slack integration (kind='slack') whose bot reads and replies in the thread. */
    integration_id: number
    /**
     * Slack message link (Copy link in Slack) to the thread's first message or any reply in it. The bot must be a member of the channel.
     * @maxLength 2048
     * @pattern ^\s*https://([A-Za-z0-9-]+\.)*slack\.com/archives/[A-Z0-9]+/p\d{16}/?([?#]\S*)?\s*$
     */
    url: string
}

/**
 * * `attribute` - attribute
 * * `resourceAttribute` - resourceAttribute
 */
export type UserFacetSettingsEntrySourceTypeEnumApi =
    (typeof UserFacetSettingsEntrySourceTypeEnumApi)[keyof typeof UserFacetSettingsEntrySourceTypeEnumApi]

export const UserFacetSettingsEntrySourceTypeEnumApi = {
    Attribute: 'attribute',
    ResourceAttribute: 'resourceAttribute',
} as const

export interface UserFacetSettingsEntryApi {
    /** The log or span attribute key this facet is based on — for example `http.status_code` or `k8s.pod.name`. */
    key: string
    /** Where the key lives: `attribute` for a plain log/span attribute, `resourceAttribute` for an OpenTelemetry resource attribute.
     *
     * * `attribute` - attribute
     * * `resourceAttribute` - resourceAttribute */
    source_type: UserFacetSettingsEntrySourceTypeEnumApi
}

export interface UserFacetSettingsApi {
    /** Ordered list of custom facets the user has pinned for this product, within the current team. Send the full list to replace the existing set. */
    custom_facets: UserFacetSettingsEntryApi[]
}

export interface PatchedUserFacetSettingsApi {
    /** Ordered list of custom facets the user has pinned for this product, within the current team. Send the full list to replace the existing set. */
    custom_facets?: UserFacetSettingsEntryApi[]
}

export interface PinnedSceneTabApi {
    /** Stable identifier for the tab. Generated client-side; safe to omit on create. */
    id?: string
    /** URL pathname the tab points at — for example `/project/123/dashboard/45` or `/project/123/insights`. Combined with `search` and `hash` to reconstruct the destination. */
    pathname?: string
    /** Query string portion of the URL, including the leading `?`. Empty string when there is no query. */
    search?: string
    /** Fragment portion of the URL, including the leading `#`. Empty string when there is no fragment. */
    hash?: string
    /** Default tab title derived from the destination scene. Used when `customTitle` is not set. */
    title?: string
    /**
     * Optional user-provided title that overrides `title` in the navigation UI.
     * @nullable
     */
    customTitle?: string | null
    /** Icon key shown next to the tab in the sidebar — for example `dashboard`, `insight`, `blank`. */
    iconType?: string
    /**
     * Scene identifier resolved from the pathname when known — used by the frontend for icon/title hints.
     * @nullable
     */
    sceneId?: string | null
    /**
     * Scene key (logic key) for the destination, paired with `sceneParams` for deeper routing context.
     * @nullable
     */
    sceneKey?: string | null
    /** Free-form scene parameters captured at pin time, used by the frontend to rehydrate the destination. */
    sceneParams?: unknown
    /** Whether this entry is pinned. Always coerced to true on save — pass true or omit. */
    pinned?: boolean
}

export interface PinnedSceneTabsApi {
    /** Ordered list of pinned navigation tabs shown in the sidebar for the authenticated user within the current team. Send the full list to replace the existing pins; omit to leave them unchanged. */
    tabs?: PinnedSceneTabApi[]
    /** Tab descriptor for the user's chosen home page — the destination opened when they click the PostHog logo or hit `/`. Set to a tab descriptor to pick a homepage, send `null` or `{}` to clear it and fall back to the project default. */
    homepage?: PinnedSceneTabApi | null
    /**
     * ID of the dashboard on the user's Today page in the current project. Setting it, or sending `null` for no dashboard, applies to this user only and replaces the project's `primary_dashboard` for them. The dashboard must belong to the current project and be visible to the user.
     * @nullable
     */
    primary_dashboard?: number | null
    /** Whether the user has chosen their own Today dashboard. When false, `primary_dashboard` is null and the project's `primary_dashboard` applies. */
    readonly primary_dashboard_is_personal: boolean
}

export interface PatchedPinnedSceneTabsApi {
    /** Ordered list of pinned navigation tabs shown in the sidebar for the authenticated user within the current team. Send the full list to replace the existing pins; omit to leave them unchanged. */
    tabs?: PinnedSceneTabApi[]
    /** Tab descriptor for the user's chosen home page — the destination opened when they click the PostHog logo or hit `/`. Set to a tab descriptor to pick a homepage, send `null` or `{}` to clear it and fall back to the project default. */
    homepage?: PinnedSceneTabApi | null
    /**
     * ID of the dashboard on the user's Today page in the current project. Setting it, or sending `null` for no dashboard, applies to this user only and replaces the project's `primary_dashboard` for them. The dashboard must belong to the current project and be visible to the user.
     * @nullable
     */
    primary_dashboard?: number | null
    /** Whether the user has chosen their own Today dashboard. When false, `primary_dashboard` is null and the project's `primary_dashboard` applies. */
    readonly primary_dashboard_is_personal?: boolean
}

export type ListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type MembersListParams = {
    /**
     * Only return members whose email address is on this domain (case-insensitive).
     */
    email_domain?: string
    /**
     * Comma-separated membership levels to return, e.g. `1,8`. Levels are 1 member, 8 admin, 15 owner.
     */
    levels?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Sort order. Defaults to `-joined_at`.
     */
    order?: string
    /**
     * When `true`, only return members whose email domain is not one of the organization's verified domains — the members who would lose access under verified-domain enforcement.
     */
    outside_verified_domains?: boolean
    /**
     * Match against member `first_name`, `last_name`, and `email`. Returns exact (case-insensitive substring) matches only; if no exact match exists, returns similar (fuzzy trigram — typos, prefix-as-you-type) matches instead. Each result's `search_match_type` is `exact` or `similar`. Capped at 200 characters.
     */
    search?: string
    /**
     * Filter members by user type. Omit to include both humans and service accounts.
     *
     * * `human` - Human
     * * `service_account` - Service account
     * @minLength 1
     */
    user_type?: MembersListUserType
}

export type MembersListUserType = (typeof MembersListUserType)[keyof typeof MembersListUserType]

export const MembersListUserType = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

export type PersonalApiKeysListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type RolesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type RolesRoleMembershipsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type ActivityLogListParams = {
    /**
     * The pagination cursor value.
     */
    cursor?: string
    /**
     * Filter by the ID of the affected resource.
     * @minLength 1
     */
    item_id?: string
    /**
     * Sort by when the entry was created. Defaults to newest first. Use created_at for oldest first when polling for new entries, so a saved cursor picks up where the last request stopped.
     *
     * * `-created_at` - -created_at
     * * `created_at` - created_at
     * @minLength 1
     */
    ordering?: string
    /**
     * Page number for pagination. When provided, uses page-based pagination ordered by most recent first.
     * @minimum 1
     */
    page?: number
    /**
     * Number of results per page (default: 100, max: 1000).
     * @minimum 1
     * @maximum 1000
     */
    page_size?: number
    /**
     * Filter by a single activity scope, e.g. "FeatureFlag", "Insight", "Dashboard", "Experiment".
     *
     * * `Cohort` - Cohort
     * * `CrossProjectDashboard` - CrossProjectDashboard
     * * `DevGatewayToken` - DevGatewayToken
     * * `FeatureFlag` - FeatureFlag
     * * `Person` - Person
     * * `Group` - Group
     * * `Insight` - Insight
     * * `Plugin` - Plugin
     * * `PluginConfig` - PluginConfig
     * * `HogFunction` - HogFunction
     * * `HogFlow` - HogFlow
     * * `DataManagement` - DataManagement
     * * `EventDefinition` - EventDefinition
     * * `PropertyDefinition` - PropertyDefinition
     * * `Notebook` - Notebook
     * * `GeneratedWidget` - GeneratedWidget
     * * `Canvas` - Canvas
     * * `Endpoint` - Endpoint
     * * `EndpointVersion` - EndpointVersion
     * * `Dashboard` - Dashboard
     * * `Replay` - Replay
     * * `Experiment` - Experiment
     * * `ExperimentHoldout` - ExperimentHoldout
     * * `ExperimentSavedMetric` - ExperimentSavedMetric
     * * `Survey` - Survey
     * * `EarlyAccessFeature` - EarlyAccessFeature
     * * `SessionRecordingPlaylist` - SessionRecordingPlaylist
     * * `ReplayScanner` - ReplayScanner
     * * `ReplayObservation` - ReplayObservation
     * * `VisionAlertConfiguration` - VisionAlertConfiguration
     * * `Comment` - Comment
     * * `Team` - Team
     * * `Project` - Project
     * * `ErrorTrackingIssue` - ErrorTrackingIssue
     * * `DataWarehouseExpression` - DataWarehouseExpression
     * * `DataWarehouseSavedQuery` - DataWarehouseSavedQuery
     * * `LegalDocument` - LegalDocument
     * * `Organization` - Organization
     * * `OrganizationDomain` - OrganizationDomain
     * * `OrganizationIPRestrictions` - OrganizationIPRestrictions
     * * `IdentityProviderConfig` - IdentityProviderConfig
     * * `OrganizationMembership` - OrganizationMembership
     * * `Role` - Role
     * * `UserGroup` - UserGroup
     * * `BatchExport` - BatchExport
     * * `BatchImport` - BatchImport
     * * `ExportedAsset` - ExportedAsset
     * * `Integration` - Integration
     * * `Annotation` - Annotation
     * * `Tag` - Tag
     * * `TaggedItem` - TaggedItem
     * * `Subscription` - Subscription
     * * `PersonalAPIKey` - PersonalAPIKey
     * * `ProjectSecretAPIKey` - ProjectSecretAPIKey
     * * `OAuthApplication` - OAuthApplication
     * * `WorkloadTrustPolicy` - WorkloadTrustPolicy
     * * `WorkloadTrustPolicyRequest` - WorkloadTrustPolicyRequest
     * * `User` - User
     * * `Action` - Action
     * * `AccountView` - AccountView
     * * `AlertConfiguration` - AlertConfiguration
     * * `Threshold` - Threshold
     * * `AlertSubscription` - AlertSubscription
     * * `ExternalDataSource` - ExternalDataSource
     * * `ExternalDataSchema` - ExternalDataSchema
     * * `Evaluation` - Evaluation
     * * `EvaluationDirectory` - EvaluationDirectory
     * * `LLMPrompt` - LLMPrompt
     * * `LLMPromptLabel` - LLMPromptLabel
     * * `LLMSkill` - LLMSkill
     * * `LLMTrace` - LLMTrace
     * * `TraceReview` - TraceReview
     * * `ScoreDefinition` - ScoreDefinition
     * * `AIGatewayCredit` - AIGatewayCredit
     * * `WebAnalyticsFilterPreset` - WebAnalyticsFilterPreset
     * * `CustomerProfileConfig` - CustomerProfileConfig
     * * `Log` - Log
     * * `LogsAlertConfiguration` - LogsAlertConfiguration
     * * `PlatformAlertConfiguration` - PlatformAlertConfiguration
     * * `LogsExclusionRule` - LogsExclusionRule
     * * `LogsRetentionRule` - LogsRetentionRule
     * * `TracesRetentionRule` - TracesRetentionRule
     * * `DashboardWidget` - DashboardWidget
     * * `ProductTour` - ProductTour
     * * `Ticket` - Ticket
     * * `TicketMacro` - TicketMacro
     * * `KnowledgeSource` - KnowledgeSource
     * * `KnowledgeLibrary` - KnowledgeLibrary
     * * `InstanceSetting` - InstanceSetting
     * * `SignalReport` - SignalReport
     * * `SignalScoutConfig` - SignalScoutConfig
     * * `SignalSourceConfig` - SignalSourceConfig
     * * `SignalTeamConfig` - SignalTeamConfig
     * * `StreamlitApp` - StreamlitApp
     * * `Metric` - Metric
     * * `TableCertification` - TableCertification
     * * `DataQualityCheck` - DataQualityCheck
     * * `DataQualityCheckSchedule` - DataQualityCheckSchedule
     * * `WarehouseSuggestion` - WarehouseSuggestion
     * * `AccessControl` - AccessControl
     * * `DataWarehouseTable` - DataWarehouseTable
     * * `DataWarehouseJoin` - DataWarehouseJoin
     * * `Billing` - Billing
     * * `Loop` - Loop
     * * `SandboxEnvironment` - SandboxEnvironment
     * * `SandboxCustomImage` - SandboxCustomImage
     * * `StamphogRepoConfig` - StamphogRepoConfig
     * * `StamphogProjectSettings` - StamphogProjectSettings
     * * `ReviewRepository` - ReviewRepository
     * * `ReviewProjectSettings` - ReviewProjectSettings
     * * `ReviewInstallationClaim` - ReviewInstallationClaim
     * * `RecommendationResolution` - RecommendationResolution
     * * `AutoresearchProjectSettings` - AutoresearchProjectSettings
     * @minLength 1
     */
    scope?: ActivityLogListScope
    /**
     * Filter by multiple activity scopes, comma-separated. Values must be valid ActivityScope enum values. E.g. "FeatureFlag,Insight".
     */
    scopes?: ActivityLogListScopesItem[]
    /**
     * Filter by user UUID who performed the action.
     */
    user?: string
}

export type ActivityLogListScope = (typeof ActivityLogListScope)[keyof typeof ActivityLogListScope]

export const ActivityLogListScope = {
    Cohort: 'Cohort',
    CrossProjectDashboard: 'CrossProjectDashboard',
    DevGatewayToken: 'DevGatewayToken',
    FeatureFlag: 'FeatureFlag',
    Person: 'Person',
    Group: 'Group',
    Insight: 'Insight',
    Plugin: 'Plugin',
    PluginConfig: 'PluginConfig',
    HogFunction: 'HogFunction',
    HogFlow: 'HogFlow',
    DataManagement: 'DataManagement',
    EventDefinition: 'EventDefinition',
    PropertyDefinition: 'PropertyDefinition',
    Notebook: 'Notebook',
    GeneratedWidget: 'GeneratedWidget',
    Canvas: 'Canvas',
    Endpoint: 'Endpoint',
    EndpointVersion: 'EndpointVersion',
    Dashboard: 'Dashboard',
    Replay: 'Replay',
    Experiment: 'Experiment',
    ExperimentHoldout: 'ExperimentHoldout',
    ExperimentSavedMetric: 'ExperimentSavedMetric',
    Survey: 'Survey',
    EarlyAccessFeature: 'EarlyAccessFeature',
    SessionRecordingPlaylist: 'SessionRecordingPlaylist',
    ReplayScanner: 'ReplayScanner',
    ReplayObservation: 'ReplayObservation',
    VisionAlertConfiguration: 'VisionAlertConfiguration',
    Comment: 'Comment',
    Team: 'Team',
    Project: 'Project',
    ErrorTrackingIssue: 'ErrorTrackingIssue',
    DataWarehouseExpression: 'DataWarehouseExpression',
    DataWarehouseSavedQuery: 'DataWarehouseSavedQuery',
    LegalDocument: 'LegalDocument',
    Organization: 'Organization',
    OrganizationDomain: 'OrganizationDomain',
    OrganizationIPRestrictions: 'OrganizationIPRestrictions',
    IdentityProviderConfig: 'IdentityProviderConfig',
    OrganizationMembership: 'OrganizationMembership',
    Role: 'Role',
    UserGroup: 'UserGroup',
    BatchExport: 'BatchExport',
    BatchImport: 'BatchImport',
    ExportedAsset: 'ExportedAsset',
    Integration: 'Integration',
    Annotation: 'Annotation',
    Tag: 'Tag',
    TaggedItem: 'TaggedItem',
    Subscription: 'Subscription',
    PersonalAPIKey: 'PersonalAPIKey',
    ProjectSecretAPIKey: 'ProjectSecretAPIKey',
    OAuthApplication: 'OAuthApplication',
    WorkloadTrustPolicy: 'WorkloadTrustPolicy',
    WorkloadTrustPolicyRequest: 'WorkloadTrustPolicyRequest',
    User: 'User',
    Action: 'Action',
    AccountView: 'AccountView',
    AlertConfiguration: 'AlertConfiguration',
    Threshold: 'Threshold',
    AlertSubscription: 'AlertSubscription',
    ExternalDataSource: 'ExternalDataSource',
    ExternalDataSchema: 'ExternalDataSchema',
    Evaluation: 'Evaluation',
    EvaluationDirectory: 'EvaluationDirectory',
    LLMPrompt: 'LLMPrompt',
    LLMPromptLabel: 'LLMPromptLabel',
    LLMSkill: 'LLMSkill',
    LLMTrace: 'LLMTrace',
    TraceReview: 'TraceReview',
    ScoreDefinition: 'ScoreDefinition',
    AIGatewayCredit: 'AIGatewayCredit',
    WebAnalyticsFilterPreset: 'WebAnalyticsFilterPreset',
    CustomerProfileConfig: 'CustomerProfileConfig',
    Log: 'Log',
    LogsAlertConfiguration: 'LogsAlertConfiguration',
    PlatformAlertConfiguration: 'PlatformAlertConfiguration',
    LogsExclusionRule: 'LogsExclusionRule',
    LogsRetentionRule: 'LogsRetentionRule',
    TracesRetentionRule: 'TracesRetentionRule',
    DashboardWidget: 'DashboardWidget',
    ProductTour: 'ProductTour',
    Ticket: 'Ticket',
    TicketMacro: 'TicketMacro',
    KnowledgeSource: 'KnowledgeSource',
    KnowledgeLibrary: 'KnowledgeLibrary',
    InstanceSetting: 'InstanceSetting',
    SignalReport: 'SignalReport',
    SignalScoutConfig: 'SignalScoutConfig',
    SignalSourceConfig: 'SignalSourceConfig',
    SignalTeamConfig: 'SignalTeamConfig',
    StreamlitApp: 'StreamlitApp',
    Metric: 'Metric',
    TableCertification: 'TableCertification',
    DataQualityCheck: 'DataQualityCheck',
    DataQualityCheckSchedule: 'DataQualityCheckSchedule',
    WarehouseSuggestion: 'WarehouseSuggestion',
    AccessControl: 'AccessControl',
    DataWarehouseTable: 'DataWarehouseTable',
    DataWarehouseJoin: 'DataWarehouseJoin',
    Billing: 'Billing',
    Loop: 'Loop',
    SandboxEnvironment: 'SandboxEnvironment',
    SandboxCustomImage: 'SandboxCustomImage',
    StamphogRepoConfig: 'StamphogRepoConfig',
    StamphogProjectSettings: 'StamphogProjectSettings',
    ReviewRepository: 'ReviewRepository',
    ReviewProjectSettings: 'ReviewProjectSettings',
    ReviewInstallationClaim: 'ReviewInstallationClaim',
    RecommendationResolution: 'RecommendationResolution',
    AutoresearchProjectSettings: 'AutoresearchProjectSettings',
} as const

/**
 * * `Cohort` - Cohort
 * * `CrossProjectDashboard` - CrossProjectDashboard
 * * `DevGatewayToken` - DevGatewayToken
 * * `FeatureFlag` - FeatureFlag
 * * `Person` - Person
 * * `Group` - Group
 * * `Insight` - Insight
 * * `Plugin` - Plugin
 * * `PluginConfig` - PluginConfig
 * * `HogFunction` - HogFunction
 * * `HogFlow` - HogFlow
 * * `DataManagement` - DataManagement
 * * `EventDefinition` - EventDefinition
 * * `PropertyDefinition` - PropertyDefinition
 * * `Notebook` - Notebook
 * * `GeneratedWidget` - GeneratedWidget
 * * `Canvas` - Canvas
 * * `Endpoint` - Endpoint
 * * `EndpointVersion` - EndpointVersion
 * * `Dashboard` - Dashboard
 * * `Replay` - Replay
 * * `Experiment` - Experiment
 * * `ExperimentHoldout` - ExperimentHoldout
 * * `ExperimentSavedMetric` - ExperimentSavedMetric
 * * `Survey` - Survey
 * * `EarlyAccessFeature` - EarlyAccessFeature
 * * `SessionRecordingPlaylist` - SessionRecordingPlaylist
 * * `ReplayScanner` - ReplayScanner
 * * `ReplayObservation` - ReplayObservation
 * * `VisionAlertConfiguration` - VisionAlertConfiguration
 * * `Comment` - Comment
 * * `Team` - Team
 * * `Project` - Project
 * * `ErrorTrackingIssue` - ErrorTrackingIssue
 * * `DataWarehouseExpression` - DataWarehouseExpression
 * * `DataWarehouseSavedQuery` - DataWarehouseSavedQuery
 * * `LegalDocument` - LegalDocument
 * * `Organization` - Organization
 * * `OrganizationDomain` - OrganizationDomain
 * * `OrganizationIPRestrictions` - OrganizationIPRestrictions
 * * `IdentityProviderConfig` - IdentityProviderConfig
 * * `OrganizationMembership` - OrganizationMembership
 * * `Role` - Role
 * * `UserGroup` - UserGroup
 * * `BatchExport` - BatchExport
 * * `BatchImport` - BatchImport
 * * `ExportedAsset` - ExportedAsset
 * * `Integration` - Integration
 * * `Annotation` - Annotation
 * * `Tag` - Tag
 * * `TaggedItem` - TaggedItem
 * * `Subscription` - Subscription
 * * `PersonalAPIKey` - PersonalAPIKey
 * * `ProjectSecretAPIKey` - ProjectSecretAPIKey
 * * `OAuthApplication` - OAuthApplication
 * * `WorkloadTrustPolicy` - WorkloadTrustPolicy
 * * `WorkloadTrustPolicyRequest` - WorkloadTrustPolicyRequest
 * * `User` - User
 * * `Action` - Action
 * * `AccountView` - AccountView
 * * `AlertConfiguration` - AlertConfiguration
 * * `Threshold` - Threshold
 * * `AlertSubscription` - AlertSubscription
 * * `ExternalDataSource` - ExternalDataSource
 * * `ExternalDataSchema` - ExternalDataSchema
 * * `Evaluation` - Evaluation
 * * `EvaluationDirectory` - EvaluationDirectory
 * * `LLMPrompt` - LLMPrompt
 * * `LLMPromptLabel` - LLMPromptLabel
 * * `LLMSkill` - LLMSkill
 * * `LLMTrace` - LLMTrace
 * * `TraceReview` - TraceReview
 * * `ScoreDefinition` - ScoreDefinition
 * * `AIGatewayCredit` - AIGatewayCredit
 * * `WebAnalyticsFilterPreset` - WebAnalyticsFilterPreset
 * * `CustomerProfileConfig` - CustomerProfileConfig
 * * `Log` - Log
 * * `LogsAlertConfiguration` - LogsAlertConfiguration
 * * `PlatformAlertConfiguration` - PlatformAlertConfiguration
 * * `LogsExclusionRule` - LogsExclusionRule
 * * `LogsRetentionRule` - LogsRetentionRule
 * * `TracesRetentionRule` - TracesRetentionRule
 * * `DashboardWidget` - DashboardWidget
 * * `ProductTour` - ProductTour
 * * `Ticket` - Ticket
 * * `TicketMacro` - TicketMacro
 * * `KnowledgeSource` - KnowledgeSource
 * * `KnowledgeLibrary` - KnowledgeLibrary
 * * `InstanceSetting` - InstanceSetting
 * * `SignalReport` - SignalReport
 * * `SignalScoutConfig` - SignalScoutConfig
 * * `SignalSourceConfig` - SignalSourceConfig
 * * `SignalTeamConfig` - SignalTeamConfig
 * * `StreamlitApp` - StreamlitApp
 * * `Metric` - Metric
 * * `TableCertification` - TableCertification
 * * `DataQualityCheck` - DataQualityCheck
 * * `DataQualityCheckSchedule` - DataQualityCheckSchedule
 * * `WarehouseSuggestion` - WarehouseSuggestion
 * * `AccessControl` - AccessControl
 * * `DataWarehouseTable` - DataWarehouseTable
 * * `DataWarehouseJoin` - DataWarehouseJoin
 * * `Billing` - Billing
 * * `Loop` - Loop
 * * `SandboxEnvironment` - SandboxEnvironment
 * * `SandboxCustomImage` - SandboxCustomImage
 * * `StamphogRepoConfig` - StamphogRepoConfig
 * * `StamphogProjectSettings` - StamphogProjectSettings
 * * `ReviewRepository` - ReviewRepository
 * * `ReviewProjectSettings` - ReviewProjectSettings
 * * `ReviewInstallationClaim` - ReviewInstallationClaim
 * * `RecommendationResolution` - RecommendationResolution
 * * `AutoresearchProjectSettings` - AutoresearchProjectSettings
 */
export type ActivityLogListScopesItem = (typeof ActivityLogListScopesItem)[keyof typeof ActivityLogListScopesItem]

export const ActivityLogListScopesItem = {
    Cohort: 'Cohort',
    CrossProjectDashboard: 'CrossProjectDashboard',
    DevGatewayToken: 'DevGatewayToken',
    FeatureFlag: 'FeatureFlag',
    Person: 'Person',
    Group: 'Group',
    Insight: 'Insight',
    Plugin: 'Plugin',
    PluginConfig: 'PluginConfig',
    HogFunction: 'HogFunction',
    HogFlow: 'HogFlow',
    DataManagement: 'DataManagement',
    EventDefinition: 'EventDefinition',
    PropertyDefinition: 'PropertyDefinition',
    Notebook: 'Notebook',
    GeneratedWidget: 'GeneratedWidget',
    Canvas: 'Canvas',
    Endpoint: 'Endpoint',
    EndpointVersion: 'EndpointVersion',
    Dashboard: 'Dashboard',
    Replay: 'Replay',
    Experiment: 'Experiment',
    ExperimentHoldout: 'ExperimentHoldout',
    ExperimentSavedMetric: 'ExperimentSavedMetric',
    Survey: 'Survey',
    EarlyAccessFeature: 'EarlyAccessFeature',
    SessionRecordingPlaylist: 'SessionRecordingPlaylist',
    ReplayScanner: 'ReplayScanner',
    ReplayObservation: 'ReplayObservation',
    VisionAlertConfiguration: 'VisionAlertConfiguration',
    Comment: 'Comment',
    Team: 'Team',
    Project: 'Project',
    ErrorTrackingIssue: 'ErrorTrackingIssue',
    DataWarehouseExpression: 'DataWarehouseExpression',
    DataWarehouseSavedQuery: 'DataWarehouseSavedQuery',
    LegalDocument: 'LegalDocument',
    Organization: 'Organization',
    OrganizationDomain: 'OrganizationDomain',
    OrganizationIPRestrictions: 'OrganizationIPRestrictions',
    IdentityProviderConfig: 'IdentityProviderConfig',
    OrganizationMembership: 'OrganizationMembership',
    Role: 'Role',
    UserGroup: 'UserGroup',
    BatchExport: 'BatchExport',
    BatchImport: 'BatchImport',
    ExportedAsset: 'ExportedAsset',
    Integration: 'Integration',
    Annotation: 'Annotation',
    Tag: 'Tag',
    TaggedItem: 'TaggedItem',
    Subscription: 'Subscription',
    PersonalAPIKey: 'PersonalAPIKey',
    ProjectSecretAPIKey: 'ProjectSecretAPIKey',
    OAuthApplication: 'OAuthApplication',
    WorkloadTrustPolicy: 'WorkloadTrustPolicy',
    WorkloadTrustPolicyRequest: 'WorkloadTrustPolicyRequest',
    User: 'User',
    Action: 'Action',
    AccountView: 'AccountView',
    AlertConfiguration: 'AlertConfiguration',
    Threshold: 'Threshold',
    AlertSubscription: 'AlertSubscription',
    ExternalDataSource: 'ExternalDataSource',
    ExternalDataSchema: 'ExternalDataSchema',
    Evaluation: 'Evaluation',
    EvaluationDirectory: 'EvaluationDirectory',
    LLMPrompt: 'LLMPrompt',
    LLMPromptLabel: 'LLMPromptLabel',
    LLMSkill: 'LLMSkill',
    LLMTrace: 'LLMTrace',
    TraceReview: 'TraceReview',
    ScoreDefinition: 'ScoreDefinition',
    AIGatewayCredit: 'AIGatewayCredit',
    WebAnalyticsFilterPreset: 'WebAnalyticsFilterPreset',
    CustomerProfileConfig: 'CustomerProfileConfig',
    Log: 'Log',
    LogsAlertConfiguration: 'LogsAlertConfiguration',
    PlatformAlertConfiguration: 'PlatformAlertConfiguration',
    LogsExclusionRule: 'LogsExclusionRule',
    LogsRetentionRule: 'LogsRetentionRule',
    TracesRetentionRule: 'TracesRetentionRule',
    DashboardWidget: 'DashboardWidget',
    ProductTour: 'ProductTour',
    Ticket: 'Ticket',
    TicketMacro: 'TicketMacro',
    KnowledgeSource: 'KnowledgeSource',
    KnowledgeLibrary: 'KnowledgeLibrary',
    InstanceSetting: 'InstanceSetting',
    SignalReport: 'SignalReport',
    SignalScoutConfig: 'SignalScoutConfig',
    SignalSourceConfig: 'SignalSourceConfig',
    SignalTeamConfig: 'SignalTeamConfig',
    StreamlitApp: 'StreamlitApp',
    Metric: 'Metric',
    TableCertification: 'TableCertification',
    DataQualityCheck: 'DataQualityCheck',
    DataQualityCheckSchedule: 'DataQualityCheckSchedule',
    WarehouseSuggestion: 'WarehouseSuggestion',
    AccessControl: 'AccessControl',
    DataWarehouseTable: 'DataWarehouseTable',
    DataWarehouseJoin: 'DataWarehouseJoin',
    Billing: 'Billing',
    Loop: 'Loop',
    SandboxEnvironment: 'SandboxEnvironment',
    SandboxCustomImage: 'SandboxCustomImage',
    StamphogRepoConfig: 'StamphogRepoConfig',
    StamphogProjectSettings: 'StamphogProjectSettings',
    ReviewRepository: 'ReviewRepository',
    ReviewProjectSettings: 'ReviewProjectSettings',
    ReviewInstallationClaim: 'ReviewInstallationClaim',
    RecommendationResolution: 'RecommendationResolution',
    AutoresearchProjectSettings: 'AutoresearchProjectSettings',
} as const

export type AdvancedActivityLogsListParams = {
    /**
     * Filter by activity types (e.g. "created", "updated", "deleted").
     */
    activities?: string[]
    /**
     * Filter by API clients that generated the activity (the x-posthog-client header, or 'scout:<skill_name>' for a scout run).
     */
    clients?: string[]
    /**
     * The pagination cursor value.
     */
    cursor?: string
    /**
     * JSON-encoded map of `detail` field paths to {operation, value} filters. Allowed operations: exact, contains, in.
     */
    detail_filters?: string
    /**
     * Upper bound on `created_at` (inclusive), as an ISO 8601 timestamp with a UTC offset, such as `2026-01-15T11:30:00Z`.
     */
    end_date?: string
    /**
     * Keep the next link valid after the last entry, so the same cursor can be re-polled as new entries arrive. Only applies with oldest-first ordering. When following, stop on an empty results list rather than on a null next link.
     */
    follow?: boolean
    /**
     * Reserved for future HogQL-based filtering.
     */
    hogql_filter?: string
    /**
     * Include the previous and new values of changed fields. Only applies when schema is ocsf. Values can contain the content of the changed object, which makes responses larger and sends that content to your security tool.
     */
    include_values?: boolean
    /**
     * Filter by client IP addresses. Accepts exact IPv4/IPv6 values or wildcard patterns using `*` (e.g. `203.0.113.*`). Multiple entries are OR-combined.
     */
    ip_addresses?: string[]
    /**
     * When set, filters rows authored by the system (no user).
     * @nullable
     */
    is_system?: boolean | null
    /**
     * Filter by the `item_id` of the affected resource(s).
     */
    item_ids?: string[]
    /**
     * Sort by when the entry was created. Defaults to newest first. Use created_at for oldest first when polling for new entries, so a saved cursor picks up where the last request stopped.
     *
     * * `-created_at` - -created_at
     * * `created_at` - created_at
     * @minLength 1
     */
    ordering?: string
    /**
     * Page number for pagination. When provided, uses page-based pagination ordered by most recent first.
     * @minimum 1
     */
    page?: number
    /**
     * Number of results per page (default: 100, max: 1000).
     * @minimum 1
     * @maximum 1000
     */
    page_size?: number
    /**
     * Response format. Set to ocsf to return Open Cybersecurity Schema Framework events for ingestion into a security tool. Omit for the default PostHog format.
     *
     * * `ocsf` - ocsf
     * @minLength 1
     */
    schema?: AdvancedActivityLogsListSchema
    /**
     * Filter by activity scopes (e.g. "FeatureFlag", "Insight").
     */
    scopes?: string[]
    /**
     * Free-text search across the `detail` JSON column.
     */
    search_text?: string
    /**
     * Lower bound on `created_at` (inclusive), as an ISO 8601 timestamp with a UTC offset, such as `2026-01-15T10:30:00Z`.
     */
    start_date?: string
    /**
     * Filter by project (team) IDs. Only honored on the organization-scoped endpoint; ignored on the project-scoped endpoint.
     */
    team_ids?: number[]
    /**
     * Filter by users who performed the activity (user UUIDs).
     */
    users?: string[]
    /**
     * When set, filters rows where the actor was impersonating another user.
     * @nullable
     */
    was_impersonated?: boolean | null
}

export type AdvancedActivityLogsListSchema =
    (typeof AdvancedActivityLogsListSchema)[keyof typeof AdvancedActivityLogsListSchema]

export const AdvancedActivityLogsListSchema = {
    Ocsf: 'ocsf',
} as const

export type ApprovalPoliciesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type ChangeRequestsListParams = {
    action_key?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    requester?: number
    resource_id?: string
    resource_type?: string
    /**
     * Multiple values may be separated by commas.
     */
    state?: string[]
}

export type CommentsListParams = {
    /**
     * When kind=task, restrict to open (incomplete) or completed tasks. Ignored when kind is not 'task'. Defaults to 'any' (no filter).
     *
     * * `any` - any
     * * `open` - open
     * * `completed` - completed
     * @minLength 1
     */
    completed?: CommentsListCompleted
    /**
     * Filter by the numeric ID of the user who wrote the comment.
     */
    created_by?: number
    /**
     * The pagination cursor value.
     */
    cursor?: string
    /**
     * Filter by the ID of the resource being commented on.
     * @minLength 1
     */
    item_id?: string
    /**
     * Filter by comment kind. 'task' returns only items intentionally created as actionable. 'comment' excludes tasks. Defaults to 'any' (no filter).
     *
     * * `any` - any
     * * `comment` - comment
     * * `task` - task
     * @minLength 1
     */
    kind?: CommentsListKind
    /**
     * Filter by resource type (e.g. Dashboard, FeatureFlag, Insight, Replay). Support-ticket scopes (Ticket, conversations_ticket) additionally require ticket API scope access.
     * @minLength 1
     */
    scope?: string
    /**
     * Full-text search within comment content.
     * @minLength 1
     */
    search?: string
    /**
     * Filter replies to a specific parent comment.
     * @minLength 1
     */
    source_comment?: string
    /**
     * Owning task for task, task_artifact, task_preview, task_browser, and canvas comment scopes.
     */
    task_id?: string
}

export type CommentsListCompleted = (typeof CommentsListCompleted)[keyof typeof CommentsListCompleted]

export const CommentsListCompleted = {
    Any: 'any',
    Open: 'open',
    Completed: 'completed',
} as const

export type CommentsListKind = (typeof CommentsListKind)[keyof typeof CommentsListKind]

export const CommentsListKind = {
    Any: 'any',
    Comment: 'comment',
    Task: 'task',
} as const

export type UserFacetSettingsRetrieveParams = {
    /**
     * Which product's custom facets to read or update.
     */
    product: UserFacetSettingsRetrieveProduct
}

export type UserFacetSettingsRetrieveProduct =
    (typeof UserFacetSettingsRetrieveProduct)[keyof typeof UserFacetSettingsRetrieveProduct]

export const UserFacetSettingsRetrieveProduct = {
    Logs: 'logs',
    Tracing: 'tracing',
} as const

export type UserFacetSettingsPartialUpdateParams = {
    /**
     * Which product's custom facets to read or update.
     */
    product: UserFacetSettingsPartialUpdateProduct
}

export type UserFacetSettingsPartialUpdateProduct =
    (typeof UserFacetSettingsPartialUpdateProduct)[keyof typeof UserFacetSettingsPartialUpdateProduct]

export const UserFacetSettingsPartialUpdateProduct = {
    Logs: 'logs',
    Tracing: 'tracing',
} as const
