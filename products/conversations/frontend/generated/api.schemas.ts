/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface AIContextAccountPropertyApi {
    /** Customer analytics account property definition id. */
    id: string
    /** Display name of the account property. */
    name: string
}

export interface AIReplyPlaybookApi {
    /** Repo default instructions, plus the PostHog overlay when docs_source is posthog. */
    readonly inherited_instructions: string
    /**
     * Team addendum on top of the inherited playbook. Null means the team inherits the default instructions.
     * @nullable
     */
    readonly custom_instructions: string | null
    /** True when a non-empty custom addendum is saved for this team. */
    readonly is_customized: boolean
    /** Version of the generic default playbook layer currently in the repo. */
    readonly default_version: number
    /**
     * Version of the PostHog overlay when docs_source is posthog; null otherwise.
     * @nullable
     */
    readonly posthog_overlay_version: number | null
    /**
     * Documentation source for this team. 'posthog' enables PostHog docs-search and the PostHog overlay.
     * @nullable
     */
    readonly docs_source: string | null
    /** Maximum character length for ai_reply_custom_instructions. */
    readonly max_chars: number
}

export interface ConfigIdApi {
    /** Email channel ID. */
    config_id: string
}

export interface EmailConfirmForwardingResponseApi {
    /** Whether the operation succeeded. */
    readonly ok: boolean
    /** Authenticated Google forwarding confirmation URL. Opening it does not verify forwarding to PostHog. */
    readonly confirmation_url: string
}

export interface EmailChannelErrorApi {
    /** Reason the request failed. */
    readonly error: string
}

/**
 * * `support` - Support
 * * `customer_communication` - Customer communication
 */
export type EmailChannelKindEnumApi = (typeof EmailChannelKindEnumApi)[keyof typeof EmailChannelKindEnumApi]

export const EmailChannelKindEnumApi = {
    Support: 'support',
    CustomerCommunication: 'customer_communication',
} as const

export interface EmailConnectApi {
    /** Email address that receives forwarded mail and sends replies. */
    from_email: string
    /**
     * Display name used for outbound email.
     * @maxLength 255
     */
    from_name: string
    /** Whether the address handles support or customer communication.
     *
     * * `support` - Support
     * * `customer_communication` - Customer communication */
    kind?: EmailChannelKindEnumApi
    /**
     * Organization member who owns a customer communication channel. Must be omitted for support.
     * @nullable
     */
    owner_id?: number | null
}

export interface EmailDnsRecordApi {
    /** DNS record type. */
    record_type?: string
    /** DNS record hostname. */
    name?: string
    /** DNS record value. */
    value?: string
    /** Mailgun verification status. */
    valid?: string
}

export interface EmailDnsRecordsApi {
    /** DNS records required for outbound sending. */
    sending_dns_records?: EmailDnsRecordApi[]
}

/**
 * * `pending_confirmation` - Pending confirmation
 * * `active` - Active
 * * `confirmation_expired` - Confirmation expired
 */
export type EmailChannelConnectionStatusEnumApi =
    (typeof EmailChannelConnectionStatusEnumApi)[keyof typeof EmailChannelConnectionStatusEnumApi]

export const EmailChannelConnectionStatusEnumApi = {
    PendingConfirmation: 'pending_confirmation',
    Active: 'active',
    ConfirmationExpired: 'confirmation_expired',
} as const

export interface EmailChannelConfigApi {
    /** Email channel ID. */
    readonly id: string
    /** Whether the channel handles support or customer communication.
     *
     * * `support` - Support
     * * `customer_communication` - Customer communication */
    readonly kind: EmailChannelKindEnumApi
    /**
     * User who owns a customer communication channel, or null for support.
     * @nullable
     */
    readonly owner_id: number | null
    /** Sender and forwarding source email address. */
    readonly from_email: string
    /** Outbound sender display name. */
    readonly from_name: string
    /** Sender name for replies a person writes, with `{author_first_name}`. Blank uses the display name. */
    readonly sender_name_template: string
    /**
     * PostHog address to configure as a forwarding destination.
     * @nullable
     */
    readonly forwarding_address: string | null
    /** Sending domain registered with Mailgun. */
    readonly domain: string
    /** Whether Mailgun verified the domain. */
    readonly domain_verified: boolean
    /** DNS records required to verify the sending domain. */
    readonly dns_records: EmailDnsRecordsApi | null
    /** Exact sender address trusted to supply the customer in X-PostHog-Requester or Reply-To. */
    readonly trusted_relay_sender: string
    /** Whether this support channel is the team's fallback sender. */
    readonly is_default: boolean
    /** Whether forwarding setup is pending, active, or expired.
     *
     * * `pending_confirmation` - Pending confirmation
     * * `active` - Active
     * * `confirmation_expired` - Confirmation expired */
    readonly connection_status: EmailChannelConnectionStatusEnumApi
    /**
     * When the pending forwarding setup expires.
     * @nullable
     */
    readonly setup_expires_at: string | null
    /** Whether an authenticated forwarding confirmation is ready for the owner. */
    readonly confirmation_available: boolean
}

export interface EmailConnectResponseApi {
    /** Whether the channel was connected. */
    readonly ok: boolean
    /** Connected email channel. */
    readonly config: EmailChannelConfigApi
}

export interface EmailChannelOperationResponseApi {
    /** Whether the operation succeeded. */
    readonly ok: boolean
}

export interface EmailSendTestResponseApi {
    /** Whether the operation succeeded. */
    readonly ok: boolean
    /** Address that received the test email. */
    readonly sent_to: string
}

export interface EmailSetDisplayNameApi {
    /** Email channel ID. */
    config_id: string
    /**
     * Display name used for outbound email.
     * @maxLength 255
     */
    from_name: string
}

export interface EmailSetSenderNameTemplateApi {
    /** Email channel ID. */
    config_id: string
    /**
     * Sender name for replies a person writes. Must contain `{author_first_name}`, which becomes the first name of the person who replied, for example `{author_first_name} at Acme`. Replies no person wrote use the channel display name. Leave blank to use the channel display name for every reply.
     * @maxLength 255
     */
    sender_name_template: string
}

export interface EmailSetTrustedRelayApi {
    /** Email channel ID. */
    config_id: string
    /** Exact sender address of a trusted email relay. Leave blank to disable relay requester recovery. */
    trusted_relay_sender: string
}

export interface EmailStatusResponseApi {
    /** Connected email channels. */
    readonly configs: readonly EmailChannelConfigApi[]
}

export interface EmailVerifyDomainResponseApi {
    /** Whether Mailgun verified the domain. */
    readonly domain_verified: boolean
    /** DNS records required to verify the domain. */
    readonly dns_records: EmailDnsRecordsApi
}

export type IntercomImportJobRegionEnumApi =
    (typeof IntercomImportJobRegionEnumApi)[keyof typeof IntercomImportJobRegionEnumApi]

export const IntercomImportJobRegionEnumApi = {
    Us: 'us',
    Eu: 'eu',
    Au: 'au',
} as const

export interface IntercomImportStartApi {
    /** Region where the Intercom workspace is hosted: us, eu, or au.
     *
     * * `us` - United States
     * * `eu` - Europe
     * * `au` - Australia */
    region?: IntercomImportJobRegionEnumApi
    /**
     * Intercom access token with permission to read conversations and contacts.
     * @maxLength 500
     */
    access_token: string
    /**
     * Optional support email channel to attach imported tickets to, so agents can reply by email. Omit or null to import tickets without an email channel.
     * @nullable
     */
    default_email_channel_id?: string | null
}

/**
 * * `pending` - Pending
 * * `running` - Running
 * * `completed` - Completed
 * * `failed` - Failed
 */
export type ZendeskImportJobStatusEnumApi =
    (typeof ZendeskImportJobStatusEnumApi)[keyof typeof ZendeskImportJobStatusEnumApi]

export const ZendeskImportJobStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

export interface IntercomImportJobApi {
    /** Unique identifier for the import job. */
    readonly id: string
    /** Current job state: pending, running, completed, or failed.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed */
    readonly status: ZendeskImportJobStatusEnumApi
    /** Intercom region used for this import job. */
    readonly region: IntercomImportJobRegionEnumApi | null
    /** Whether a stored Intercom access token exists for this job (the token is never returned). */
    readonly has_credentials: boolean
    /** Total number of conversations discovered for import. */
    readonly total_conversations: number
    /** Number of conversations processed so far. */
    readonly processed_conversations: number
    /** Number of conversations imported as tickets. */
    readonly imported_conversations: number
    /** Number of conversations skipped because they were already imported. */
    readonly skipped_conversations: number
    /** Number of conversations that failed to import. */
    readonly failed_conversations: number
    /**
     * When the import started running.
     * @nullable
     */
    readonly started_at: string | null
    /**
     * When the import reached a terminal state.
     * @nullable
     */
    readonly finished_at: string | null
    /**
     * Generic, user-safe error message when the job failed.
     * @nullable
     */
    readonly latest_error: string | null
    /** When the import job was created. */
    readonly created_at: string
    /** When the import job was last updated. */
    readonly updated_at: string
}

export interface IntercomImportErrorApi {
    /** Human-readable error message. */
    detail: string
}

/**
 * * `shared` - Everyone in the project
 * * `personal` - Only the creator
 */
export type TicketMacroVisibilityEnumApi =
    (typeof TicketMacroVisibilityEnumApi)[keyof typeof TicketMacroVisibilityEnumApi]

export const TicketMacroVisibilityEnumApi = {
    Shared: 'shared',
    Personal: 'personal',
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

export interface TicketMacroApi {
    /** UUID of the macro. */
    readonly id: string
    /**
     * Name shown in the macro list and the composer menu.
     * @maxLength 200
     */
    name: string
    /**
     * Slash command for this macro, without the leading slash. Lowercase letters, numbers, and hyphens. A shared shortcut is unique among the project's shared macros, and a personal one among the creator's personal macros. Null when the macro has no shortcut.
     * @maxLength 50
     * @nullable
     */
    shortcut?: string | null
    /**
     * Reply text in markdown. May contain {{customer.first_name}}, {{customer.name}}, {{customer.email}}, {{agent.first_name}}, {{agent.name}}, and {{ticket.number}}. Variables are filled in when an agent inserts the macro.
     * @maxLength 10000
     */
    body: string
    /** Who can see and use the macro. 'shared' is everyone in the project, the default. 'personal' is only the person who created it.
     *
     * * `shared` - Everyone in the project
     * * `personal` - Only the creator */
    visibility?: TicketMacroVisibilityEnumApi
    /** How many times agents have inserted this macro. */
    readonly usage_count: number
    /**
     * When an agent last inserted this macro. Null if it has never been used.
     * @nullable
     */
    readonly last_used_at: string | null
    /** When the macro was created. */
    readonly created_at: string
    /**
     * When the macro was last edited. Null until the first edit.
     * @nullable
     */
    readonly updated_at: string | null
    /** The user who created this macro. Null when that user was deleted. */
    readonly created_by: UserBasicApi | null
}

export interface PaginatedTicketMacroListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TicketMacroApi[]
}

export interface PatchedTicketMacroApi {
    /** UUID of the macro. */
    readonly id?: string
    /**
     * Name shown in the macro list and the composer menu.
     * @maxLength 200
     */
    name?: string
    /**
     * Slash command for this macro, without the leading slash. Lowercase letters, numbers, and hyphens. A shared shortcut is unique among the project's shared macros, and a personal one among the creator's personal macros. Null when the macro has no shortcut.
     * @maxLength 50
     * @nullable
     */
    shortcut?: string | null
    /**
     * Reply text in markdown. May contain {{customer.first_name}}, {{customer.name}}, {{customer.email}}, {{agent.first_name}}, {{agent.name}}, and {{ticket.number}}. Variables are filled in when an agent inserts the macro.
     * @maxLength 10000
     */
    body?: string
    /** Who can see and use the macro. 'shared' is everyone in the project, the default. 'personal' is only the person who created it.
     *
     * * `shared` - Everyone in the project
     * * `personal` - Only the creator */
    visibility?: TicketMacroVisibilityEnumApi
    /** How many times agents have inserted this macro. */
    readonly usage_count?: number
    /**
     * When an agent last inserted this macro. Null if it has never been used.
     * @nullable
     */
    readonly last_used_at?: string | null
    /** When the macro was created. */
    readonly created_at?: string
    /**
     * When the macro was last edited. Null until the first edit.
     * @nullable
     */
    readonly updated_at?: string | null
    /** The user who created this macro. Null when that user was deleted. */
    readonly created_by?: UserBasicApi | null
}

export interface PylonImportStartApi {
    /**
     * Pylon API token whose role can read issues, messages, and contacts. The region (US or EU) is detected from the token.
     * @maxLength 500
     */
    api_token: string
    /**
     * Optional support email channel to attach imported tickets to, so agents can reply by email. Omit or null to import tickets without an email channel.
     * @nullable
     */
    default_email_channel_id?: string | null
}

export type PylonImportJobRegionEnumApi = (typeof PylonImportJobRegionEnumApi)[keyof typeof PylonImportJobRegionEnumApi]

export const PylonImportJobRegionEnumApi = {
    Us: 'us',
    Eu: 'eu',
} as const

export interface PylonImportJobApi {
    /** Unique identifier for the import job. */
    readonly id: string
    /** Current job state: pending, running, completed, or failed.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed */
    readonly status: ZendeskImportJobStatusEnumApi
    /** Pylon region the API token belongs to: us or eu. */
    readonly region: PylonImportJobRegionEnumApi | null
    /** Whether a stored Pylon API token exists for this job (the token is never returned). */
    readonly has_credentials: boolean
    /** Total number of issues discovered for import. */
    readonly total_issues: number
    /** Number of issues processed so far. */
    readonly processed_issues: number
    /** Number of issues imported as tickets. */
    readonly imported_issues: number
    /** Number of issues skipped because they were already imported. */
    readonly skipped_issues: number
    /** Number of issues that failed to import. */
    readonly failed_issues: number
    /**
     * When the import started running.
     * @nullable
     */
    readonly started_at: string | null
    /**
     * When the import reached a terminal state.
     * @nullable
     */
    readonly finished_at: string | null
    /**
     * Generic, user-safe error message when the job failed.
     * @nullable
     */
    readonly latest_error: string | null
    /** When the import job was created. */
    readonly created_at: string
    /** When the import job was last updated. */
    readonly updated_at: string
}

export interface PylonImportErrorApi {
    /** Human-readable error message. */
    detail: string
}

export interface SigningSecretApi {
    /**
     * Raw secret used to compute widget identity verification hashes (HMAC). Null until one exists.
     * @nullable
     */
    readonly secret: string | null
    /**
     * When the secret last changed, or null when no secret exists yet.
     * @nullable
     */
    readonly updated_at: string | null
    /**
     * Until when the previous secret keeps verifying after a rotation, or null when no grace window is active.
     * @nullable
     */
    readonly previous_secret_valid_until: string | null
}

/**
 * * `widget` - Widget
 * * `email` - Email
 * * `slack` - Slack
 * * `teams` - Microsoft Teams
 * * `github` - GitHub
 */
export type ChannelEnumApi = (typeof ChannelEnumApi)[keyof typeof ChannelEnumApi]

export const ChannelEnumApi = {
    Widget: 'widget',
    Email: 'email',
    Slack: 'slack',
    Teams: 'teams',
    Github: 'github',
} as const

/**
 * * `slack_channel_message` - Channel message
 * * `slack_bot_mention` - Bot mention
 * * `slack_emoji_reaction` - Emoji reaction
 * * `teams_channel_message` - Teams channel message
 * * `teams_bot_mention` - Teams bot mention
 * * `widget_embedded` - Widget
 * * `widget_api` - API
 * * `github_issue` - GitHub issue
 */
export type ChannelDetailEnumApi = (typeof ChannelDetailEnumApi)[keyof typeof ChannelDetailEnumApi]

export const ChannelDetailEnumApi = {
    SlackChannelMessage: 'slack_channel_message',
    SlackBotMention: 'slack_bot_mention',
    SlackEmojiReaction: 'slack_emoji_reaction',
    TeamsChannelMessage: 'teams_channel_message',
    TeamsBotMention: 'teams_bot_mention',
    WidgetEmbedded: 'widget_embedded',
    WidgetApi: 'widget_api',
    GithubIssue: 'github_issue',
} as const

/**
 * * `new` - New
 * * `open` - Open
 * * `pending` - Pending
 * * `on_hold` - On hold
 * * `resolved` - Resolved
 */
export type TicketStatusEnumApi = (typeof TicketStatusEnumApi)[keyof typeof TicketStatusEnumApi]

export const TicketStatusEnumApi = {
    New: 'new',
    Open: 'open',
    Pending: 'pending',
    OnHold: 'on_hold',
    Resolved: 'resolved',
} as const

/**
 * * `low` - Low
 * * `medium` - Medium
 * * `high` - High
 * * `critical` - Critical
 */
export type TicketPriorityEnumApi = (typeof TicketPriorityEnumApi)[keyof typeof TicketPriorityEnumApi]

export const TicketPriorityEnumApi = {
    Low: 'low',
    Medium: 'medium',
    High: 'high',
    Critical: 'critical',
} as const

/**
 * @nullable
 */
export type TicketAssignmentApiUser = { [key: string]: string } | null

/**
 * @nullable
 */
export type TicketAssignmentApiRole = { [key: string]: string } | null

/**
 * Serializer for ticket assignment (user or role).
 */
export interface TicketAssignmentApi {
    /** @nullable */
    readonly id: string | null
    readonly type: string
    /** @nullable */
    readonly user: TicketAssignmentApiUser
    /** @nullable */
    readonly role: TicketAssignmentApiRole
}

export type LastMessageFromEnumApi = (typeof LastMessageFromEnumApi)[keyof typeof LastMessageFromEnumApi]

export const LastMessageFromEnumApi = {
    Customer: 'customer',
    Teammate: 'teammate',
    Ai: 'ai',
    Workflow: 'workflow',
} as const

export type AiHandoffReasonEnumApi = (typeof AiHandoffReasonEnumApi)[keyof typeof AiHandoffReasonEnumApi]

export const AiHandoffReasonEnumApi = {
    ReplyReady: 'reply_ready',
    QuestionReady: 'question_ready',
    NeedsAnswer: 'needs_answer',
} as const

export type TicketPersonApiProperties = { [key: string]: unknown }

/**
 * Minimal person serializer for embedding in ticket responses.
 */
export interface TicketPersonApi {
    readonly id: string
    readonly name: string
    readonly distinct_ids: readonly string[]
    readonly properties: TicketPersonApiProperties
    readonly created_at: string
    readonly is_identified: boolean
}

/**
 * Context captured with the ticket. Values are strings, numbers or booleans. Keys are whatever the widget sent, commonly current_url, replay_url, browser, os and sdk_version.
 */
export type TicketApiSessionContext = {
    /** Page the reporter was on. */
    readonly current_url?: string
    /** Replay of the session the ticket came from. */
    readonly replay_url?: string
    [key: string]: unknown
}

/**
 * Mixin for serializers to add user access control fields
 */
export interface TicketApi {
    readonly id: string
    readonly ticket_number: number
    readonly channel_source: ChannelEnumApi
    readonly channel_detail: ChannelDetailEnumApi | null
    readonly distinct_id: string
    /** Ticket status: new, open, pending, on_hold, or resolved
     *
     * * `new` - New
     * * `open` - Open
     * * `pending` - Pending
     * * `on_hold` - On hold
     * * `resolved` - Resolved */
    status?: TicketStatusEnumApi
    /** Ticket priority: low, medium, high, or critical. Null if unset.
     *
     * * `low` - Low
     * * `medium` - Medium
     * * `high` - High
     * * `critical` - Critical */
    priority?: TicketPriorityEnumApi | BlankEnumApi | null
    readonly assignee: TicketAssignmentApi
    /** Customer-provided traits such as name and email */
    anonymous_traits?: unknown
    /**
     * Trust signal indicating whether the ticket's claimed identity was attested by the server (widget HMAC, SPF-authenticated email, or a signature-validated platform webhook). True when verified, false when assessed but not attested, null when unknown (e.g. created before this signal existed).
     * @nullable
     */
    readonly identity_verified: boolean | null
    ai_resolved?: boolean
    /** @nullable */
    escalation_reason?: string | null
    /** AI support pipeline triage and outcome (status, result, ticket_type, confidence, attempts, verdict, blocker, sources). Retrieve hydrates sources from citations. */
    readonly ai_triage: unknown
    readonly created_at: string
    readonly updated_at: string
    readonly message_count: number
    /** @nullable */
    readonly last_message_at: string | null
    /** @nullable */
    readonly last_message_text: string | null
    /** Who wrote the latest customer-visible message: customer, teammate, ai, or workflow. Private notes are skipped. Null when the ticket has no public messages. */
    readonly last_message_from: LastMessageFromEnumApi | null
    /**
     * User ID of the teammate who wrote the latest customer-visible message. Null otherwise.
     * @nullable
     */
    readonly last_message_author_id: number | null
    /** What the finished AI run asks of a teammate: reply_ready (a drafted reply to review and send), question_ready (a drafted clarifying question), or needs_answer (the AI could not draft a reply). Null when the AI has not finished, or when its reply went to the customer. */
    readonly ai_handoff_reason: AiHandoffReasonEnumApi | null
    /**
     * First characters of the latest private AI note on the ticket. Only set on list requests that pass `ai_handoff`. Null otherwise.
     * @nullable
     */
    readonly ai_note_preview: string | null
    readonly unread_team_count: number
    readonly unread_customer_count: number
    /** @nullable */
    readonly session_id: string | null
    /** Context captured with the ticket. Values are strings, numbers or booleans. Keys are whatever the widget sent, commonly current_url, replay_url, browser, os and sdk_version. */
    readonly session_context: TicketApiSessionContext
    /**
     * SLA deadline set via workflows. Null means no SLA.
     * @nullable
     */
    sla_due_at?: string | null
    /** @nullable */
    snoozed_until?: string | null
    /** @nullable */
    readonly slack_channel_id: string | null
    /** @nullable */
    readonly slack_thread_ts: string | null
    /** @nullable */
    readonly slack_team_id: string | null
    /** @nullable */
    readonly email_subject: string | null
    /** @nullable */
    readonly email_from: string | null
    /** @nullable */
    readonly email_to: string | null
    readonly cc_participants: unknown
    /** @nullable */
    readonly github_repo: string | null
    /** @nullable */
    readonly github_issue_number: number | null
    /** @nullable */
    readonly zendesk_ticket_id: number | null
    /**
     * Intercom conversation id when the ticket was imported from Intercom. Null otherwise.
     * @nullable
     */
    readonly intercom_conversation_id: string | null
    /**
     * Pylon issue id when the ticket was imported from Pylon. Null otherwise.
     * @nullable
     */
    readonly pylon_issue_id: string | null
    /**
     * Customer's PostHog organization group key, resolved at ticket creation. Null when unknown.
     * @nullable
     */
    readonly organization_id: string | null
    /**
     * How organization_id was resolved: 'person' (from the requester's identity) or 'slack_channel_account' (inferred from the customer analytics account linked to the ticket's Slack channel). Null when organization_id is unset.
     * @nullable
     */
    readonly organization_id_source: string | null
    readonly person: TicketPersonApi | null
    tags?: unknown[]
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
}

export interface PaginatedTicketListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TicketApi[]
}

/**
 * Assign the ticket to a user.
 */
export type UserTicketAssigneeRequestApiType =
    (typeof UserTicketAssigneeRequestApiType)[keyof typeof UserTicketAssigneeRequestApiType]

export const UserTicketAssigneeRequestApiType = {
    User: 'user',
} as const

export interface UserTicketAssigneeRequestApi {
    /** Assign the ticket to a user. */
    type: UserTicketAssigneeRequestApiType
    /** User ID. */
    id: number
}

/**
 * Assign the ticket to a role.
 */
export type RoleTicketAssigneeRequestApiType =
    (typeof RoleTicketAssigneeRequestApiType)[keyof typeof RoleTicketAssigneeRequestApiType]

export const RoleTicketAssigneeRequestApiType = {
    Role: 'role',
} as const

export interface RoleTicketAssigneeRequestApi {
    /** Assign the ticket to a role. */
    type: RoleTicketAssigneeRequestApiType
    /** Role ID. */
    id: string
}

export type TicketAssigneeRequestApi = UserTicketAssigneeRequestApi | RoleTicketAssigneeRequestApi

/**
 * * `add` - add
 * * `remove` - remove
 * * `set` - set
 */
export type BulkUpdateTagsActionEnumApi = (typeof BulkUpdateTagsActionEnumApi)[keyof typeof BulkUpdateTagsActionEnumApi]

export const BulkUpdateTagsActionEnumApi = {
    Add: 'add',
    Remove: 'remove',
    Set: 'set',
} as const

/**
 * Fields accepted when updating a ticket.
 */
export interface TicketUpdateRequestApi {
    /** Ticket status: new, open, pending, on_hold, or resolved.
     *
     * * `new` - New
     * * `open` - Open
     * * `pending` - Pending
     * * `on_hold` - On hold
     * * `resolved` - Resolved */
    status?: TicketStatusEnumApi
    /** Ticket priority: low, medium, high, or critical. Pass null to clear it.
     *
     * * `low` - Low
     * * `medium` - Medium
     * * `high` - High
     * * `critical` - Critical */
    priority?: TicketPriorityEnumApi | BlankEnumApi | null
    /** User or role to assign. Pass null to remove the current assignee. */
    assignee?: TicketAssigneeRequestApi | null
    /** Customer details such as name and email. */
    anonymous_traits?: unknown
    /** Whether AI resolved the ticket. */
    ai_resolved?: boolean
    /**
     * Reason the ticket was escalated. Pass null to clear it.
     * @nullable
     */
    escalation_reason?: string | null
    /**
     * SLA deadline. Pass null to clear it.
     * @nullable
     */
    sla_due_at?: string | null
    /**
     * Time to reopen the ticket. Pass null to reopen it now.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * Tag names to apply to the ticket, each up to 255 characters. By default the list replaces the ticket's current tags; see tags_mode. A request can add up to 100 new tags.
     * @items.maxLength 255
     */
    tags?: string[]
    /** How tags apply: 'set' replaces the ticket's current tags, 'add' keeps them and adds these, 'remove' deletes only these. Defaults to 'set'.
     *
     * * `add` - add
     * * `remove` - remove
     * * `set` - set */
    tags_mode?: BulkUpdateTagsActionEnumApi
}

/**
 * Fields accepted when updating a ticket.
 */
export interface PatchedTicketUpdateRequestApi {
    /** Ticket status: new, open, pending, on_hold, or resolved.
     *
     * * `new` - New
     * * `open` - Open
     * * `pending` - Pending
     * * `on_hold` - On hold
     * * `resolved` - Resolved */
    status?: TicketStatusEnumApi
    /** Ticket priority: low, medium, high, or critical. Pass null to clear it.
     *
     * * `low` - Low
     * * `medium` - Medium
     * * `high` - High
     * * `critical` - Critical */
    priority?: TicketPriorityEnumApi | BlankEnumApi | null
    /** User or role to assign. Pass null to remove the current assignee. */
    assignee?: TicketAssigneeRequestApi | null
    /** Customer details such as name and email. */
    anonymous_traits?: unknown
    /** Whether AI resolved the ticket. */
    ai_resolved?: boolean
    /**
     * Reason the ticket was escalated. Pass null to clear it.
     * @nullable
     */
    escalation_reason?: string | null
    /**
     * SLA deadline. Pass null to clear it.
     * @nullable
     */
    sla_due_at?: string | null
    /**
     * Time to reopen the ticket. Pass null to reopen it now.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * Tag names to apply to the ticket, each up to 255 characters. By default the list replaces the ticket's current tags; see tags_mode. A request can add up to 100 new tags.
     * @items.maxLength 255
     */
    tags?: string[]
    /** How tags apply: 'set' replaces the ticket's current tags, 'add' keeps them and adds these, 'remove' deletes only these. Defaults to 'set'.
     *
     * * `add` - add
     * * `remove` - remove
     * * `set` - set */
    tags_mode?: BulkUpdateTagsActionEnumApi
}

/**
 * * `good` - good
 * * `bad` - bad
 */
export type RatingEnumApi = (typeof RatingEnumApi)[keyof typeof RatingEnumApi]

export const RatingEnumApi = {
    Good: 'good',
    Bad: 'bad',
} as const

/**
 * * `wrong_facts` - Wrong or made-up facts
 * * `missed_question` - Missed the customer's question
 * * `too_vague` - Too vague to act on
 * * `wrong_tone` - Wrong tone or style
 * * `should_not_run` - Should not have run on this ticket
 */
export type AiFeedbackReasonEnumApi = (typeof AiFeedbackReasonEnumApi)[keyof typeof AiFeedbackReasonEnumApi]

export const AiFeedbackReasonEnumApi = {
    WrongFacts: 'wrong_facts',
    MissedQuestion: 'missed_question',
    TooVague: 'too_vague',
    WrongTone: 'wrong_tone',
    ShouldNotRun: 'should_not_run',
} as const

/**
 * Payload for recording reviewer feedback on an AI reply.
 */
export interface AiFeedbackRequestApi {
    /**
     * ID of the AI message being rated.
     * @maxLength 200
     */
    message_id: string
    /** Reviewer rating: good or bad.
     *
     * * `good` - good
     * * `bad` - bad */
    rating: RatingEnumApi
    /**
     * Optional text explaining a bad rating.
     * @maxLength 2000
     */
    feedback_text?: string
    /**
     * Optional reasons for a bad rating. Ignored for a good rating.
     * @maxItems 5
     */
    reasons?: AiFeedbackReasonEnumApi[]
}

/**
 * * `used` - used
 * * `edited` - edited
 */
export type AiDraftHumanOutcomeEnumApi = (typeof AiDraftHumanOutcomeEnumApi)[keyof typeof AiDraftHumanOutcomeEnumApi]

export const AiDraftHumanOutcomeEnumApi = {
    Used: 'used',
    Edited: 'edited',
} as const

/**
 * Payload for recording whether a human adopted an AI draft.
 */
export interface AiHumanOutcomeRequestApi {
    /**
     * ID of the private AI draft being adopted.
     * @maxLength 200
     */
    message_id: string
    /** used when the human inserts the draft as-is; edited after they change it in the composer.
     *
     * * `used` - used
     * * `edited` - edited */
    outcome: AiDraftHumanOutcomeEnumApi
}

export interface TicketErrorApi {
    /** Human-readable error message. */
    detail: string
    /** Machine-readable error code. */
    error_type?: string
}

/**
 * Returned when a Support AI run was started for a ticket.
 */
export interface AiRerunResponseApi {
    /** ID of the Support AI run that was started. */
    workflow_id: string
}

export interface TicketAttachmentApi {
    /** ID of the stored file. */
    id: string
    /** Download URL of the stored file. A document on a widget ticket needs a signed-in team member. */
    url: string
    /** Sanitized file name. */
    name: string
    /** Stored content type. Inline-safe images come back as their decoded image type. */
    content_type: string
}

/**
 * * `github` - GitHub
 * * `gitlab` - GitLab
 * * `linear` - Linear
 * * `jira` - Jira
 */
export type TicketExternalReferenceProviderEnumApi =
    (typeof TicketExternalReferenceProviderEnumApi)[keyof typeof TicketExternalReferenceProviderEnumApi]

export const TicketExternalReferenceProviderEnumApi = {
    Github: 'github',
    Gitlab: 'gitlab',
    Linear: 'linear',
    Jira: 'jira',
} as const

/**
 * * `issue` - Issue
 * * `pull_request` - Pull request
 */
export type ExternalResourceTypeEnumApi = (typeof ExternalResourceTypeEnumApi)[keyof typeof ExternalResourceTypeEnumApi]

export const ExternalResourceTypeEnumApi = {
    Issue: 'issue',
    PullRequest: 'pull_request',
} as const

export interface TicketExternalReferenceApi {
    /** UUID of the link between the ticket and the issue. */
    readonly id: string
    /** The tracker the issue is in.
     *
     * * `github` - GitHub
     * * `gitlab` - GitLab
     * * `linear` - Linear
     * * `jira` - Jira */
    readonly provider: TicketExternalReferenceProviderEnumApi
    /** The issue's identifier in the tracker, such as 'repo#123', 'ENG-42' or 'PROJ-7'. */
    readonly external_id: string
    /** Link to the issue in the tracker. */
    readonly url: string
    /** The issue title when it was linked. Can be empty. */
    readonly title: string
    /** When the issue was linked to the ticket. */
    readonly created_at: string
    /** Whether the link points at an issue or at a pull request. Only GitHub links can be pull requests. */
    readonly resource_type: ExternalResourceTypeEnumApi
    /** Whether an agent shared this pull request with the customer of the ticket. The customer sees its title and status, never its link. Always false for an issue. The project setting that shares all linked pull requests is not reflected here. */
    readonly shared_with_customer: boolean
}

export interface ExternalIssueCreateConfigApi {
    /**
     * Title (Jira: summary) of the new issue.
     * @maxLength 500
     */
    title: string
    /**
     * GitHub and GitLab: the issue body in markdown. A link back to the ticket is added to it.
     * @maxLength 20000
     */
    body?: string
    /**
     * Linear and Jira: the issue description. Jira gets a link back to the ticket in it; Linear gets the link as an attachment.
     * @maxLength 20000
     */
    description?: string
    /**
     * GitHub only: the repository name to create the issue in, without the owner.
     * @maxLength 100
     */
    repository?: string
    /**
     * Linear only: the ID of the Linear team.
     * @maxLength 100
     */
    team_id?: string
    /**
     * Jira only: the key of the Jira project.
     * @maxLength 100
     */
    project_key?: string
}

export interface ExternalIssueIdentifiersApi {
    /**
     * GitHub only: the repository name, without the owner.
     * @maxLength 100
     */
    repository?: string
    /**
     * GitHub only: the number of the issue or pull request.
     * @minimum 1
     */
    number?: number
    /** GitHub only: 'pull_request' when the number is a pull request. Leave it out for an issue.
     *
     * * `issue` - Issue
     * * `pull_request` - Pull request */
    resource_type?: ExternalResourceTypeEnumApi
    /**
     * GitLab only: the issue's number in the project (iid).
     * @minimum 1
     */
    issue_id?: number
    /**
     * Linear only: the issue identifier, such as 'ENG-42'.
     * @maxLength 100
     */
    id?: string
    /**
     * Jira only: the issue key, such as 'PROJ-7'.
     * @maxLength 100
     */
    key?: string
}

export interface TicketExternalReferenceCreateRequestApi {
    /** ID of the project's GitHub, GitLab, Linear or Jira integration to use. */
    integration_id: number
    /** Create a new issue with these fields. Send either new_issue or existing_issue, not both. */
    new_issue?: ExternalIssueCreateConfigApi
    /** Link an issue or a GitHub pull request that already exists, identified by these fields. Send either new_issue or existing_issue, not both. */
    existing_issue?: ExternalIssueIdentifiersApi
    /**
     * With existing_issue: the issue title to show on the ticket.
     * @maxLength 500
     */
    title?: string
}

export interface TicketExternalReferenceErrorApi {
    /** Why the request failed. */
    detail: string
}

export interface PatchedTicketExternalReferenceUpdateApi {
    /** True to show this pull request's title and status to the customer of the ticket, false to stop. Only a linked pull request can be shared. */
    shared_with_customer?: boolean
}

/**
 * * `open` - Open
 * * `in_progress` - In progress
 * * `done` - Done
 * * `canceled` - Canceled
 */
export type ExternalIssueStatusCategoryEnumApi =
    (typeof ExternalIssueStatusCategoryEnumApi)[keyof typeof ExternalIssueStatusCategoryEnumApi]

export const ExternalIssueStatusCategoryEnumApi = {
    Open: 'open',
    InProgress: 'in_progress',
    Done: 'done',
    Canceled: 'canceled',
} as const

/**
 * * `open` - Open
 * * `draft` - Draft
 * * `merged` - Merged
 * * `closed` - Closed
 */
export type ExternalPullRequestStateEnumApi =
    (typeof ExternalPullRequestStateEnumApi)[keyof typeof ExternalPullRequestStateEnumApi]

export const ExternalPullRequestStateEnumApi = {
    Open: 'open',
    Draft: 'draft',
    Merged: 'merged',
    Closed: 'closed',
} as const

export interface LinkedPullRequestApi {
    /** The identifier of the pull request or merge request in the tracker, such as 'repo#124' or '!124'. */
    external_id: string
    /** The title of the pull request or merge request. */
    title: string
    /** Link to the pull request or merge request in the tracker. */
    url: string
    /** Where the pull request or merge request is: open, draft, merged, or closed without a merge.
     *
     * * `open` - Open
     * * `draft` - Draft
     * * `merged` - Merged
     * * `closed` - Closed */
    state: ExternalPullRequestStateEnumApi
}

export interface TicketExternalReferenceStatusApi {
    /** UUID of the link between the ticket and the issue. */
    reference_id: string
    /** Where the issue is in its workflow, in terms that are the same for every tracker: open (not started), in_progress, done, or canceled (closed without being done).
     *
     * * `open` - Open
     * * `in_progress` - In progress
     * * `done` - Done
     * * `canceled` - Canceled */
    category: ExternalIssueStatusCategoryEnumApi
    /** The tracker's own name for the status, such as 'Open', 'In review' or 'Closed as not planned'. For a linked GitHub pull request: 'Draft', 'Open', 'Review required', 'Changes requested', 'Approved', 'Merged' or 'Closed'. */
    label: string
    /** GitHub and GitLab only: the pull requests or merge requests linked to close the issue. Empty for the other trackers and for a linked pull request. */
    pull_requests: LinkedPullRequestApi[]
}

/**
 * * `customer_message` - Customer message
 * * `sent_reply` - Sent reply
 * * `internal_note` - Internal note
 * * `ai_draft` - AI draft
 */
export type TicketMessageTypeEnumApi = (typeof TicketMessageTypeEnumApi)[keyof typeof TicketMessageTypeEnumApi]

export const TicketMessageTypeEnumApi = {
    CustomerMessage: 'customer_message',
    SentReply: 'sent_reply',
    InternalNote: 'internal_note',
    AiDraft: 'ai_draft',
} as const

/**
 * A single message in a ticket thread (output-only).
 */
export interface TicketMessageApi {
    /** Message (comment) UUID. */
    readonly id: string
    /** What the message is, and whether it was sent to the customer. customer_message: written by the customer. sent_reply: a reply sent to the customer by a teammate, a workflow or the AI. It does not confirm that the customer received it, because delivery can fail. internal_note: a note for the team only. It was never sent to the customer. ai_draft: a reply or question the AI wrote for a teammate to review. It was never sent to the customer.
     *
     * * `customer_message` - Customer message
     * * `sent_reply` - Sent reply
     * * `internal_note` - Internal note
     * * `ai_draft` - AI draft */
    readonly message_type: TicketMessageTypeEnumApi
    /** Plain-text message body. */
    readonly content: string
    /** TipTap rich content JSON, if any. */
    readonly rich_content: unknown
    /** One of: customer, support, AI. */
    readonly author_type: string
    /** Display name of the author. */
    readonly author_name: string
    /**
     * Email of the authoring PostHog user, when the message was written by one (support replies and internal notes). Null for customer and AI messages.
     * @nullable
     */
    readonly author_email: string | null
    /** True for internal notes not visible to the customer. */
    readonly is_private: boolean
    /** True when the complete inbound email body can be retrieved. */
    readonly has_full_email_content: boolean
    /** Edit count. 0 means never edited. */
    readonly version: number
    readonly created_at: string
}

export interface PaginatedTicketMessageListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TicketMessageApi[]
}

export interface TicketFullEmailApi {
    /** Full inbound email body in Markdown. */
    readonly content: string
}

/**
 * Payload for adding a private note to a ticket. It has no privacy field: the note is always private.
 */
export interface TicketNoteCreateRequestApi {
    /**
     * Note content in markdown. The note is visible to your team only and is never sent to the customer.
     * @maxLength 5000
     */
    message: string
    /** Optional TipTap rich content JSON for the note. Omit it to show the markdown message. Each image src must be the url of an image uploaded to this project. */
    rich_content?: unknown
}

/**
 * Payload for updating a private note on a ticket.
 */
export interface PatchedTicketNoteUpdateRequestApi {
    /**
     * Updated note content in markdown.
     * @maxLength 5000
     */
    message?: string
    /** Optional TipTap rich content JSON. Omit or pass null to clear previous rich content so the thread falls back to the markdown message. Each image src must be the url of an image uploaded to this project. */
    rich_content?: unknown
}

/**
 * Payload for posting a reply or internal note to a ticket.
 */
export interface TicketReplyRequestApi {
    /**
     * Reply content in markdown.
     * @maxLength 5000
     */
    message: string
    /** If true, store as an internal note (not sent to the customer). If false, the reply is delivered to the customer over the ticket's channel. */
    is_private?: boolean
    /** Optional TipTap rich content JSON for formatted messages. When set, channels deliver this instead of message. Images need it: add a node {"type": "image", "attrs": {"src": <url>, "alt": <text>}} to the "doc" content. Each src must be the url of an image uploaded to this project, or the request fails with a 400. */
    rich_content?: unknown
}

export interface TicketAiHandoffCountsResponseApi {
    /**
     * Tickets the AI agent has handed to a teammate and that nobody has replied to since.
     * @minimum 0
     */
    total: number
    /**
     * Handoffs with a drafted reply to review and send.
     * @minimum 0
     */
    reply_ready: number
    /**
     * Handoffs with a drafted clarifying question to review and send.
     * @minimum 0
     */
    question_ready: number
    /**
     * Handoffs where the AI agent could not draft a reply.
     * @minimum 0
     */
    needs_answer: number
    /**
     * New or open tickets the AI agent is still working on.
     * @minimum 0
     */
    in_progress: number
}

export interface BulkUpdateStatusRequestApi {
    /**
     * List of ticket UUIDs to update.
     * @maxItems 500
     */
    ids: string[]
    /** New status to apply to all selected tickets: new, open, pending, on_hold, or resolved.
     *
     * * `new` - New
     * * `open` - Open
     * * `pending` - Pending
     * * `on_hold` - On hold
     * * `resolved` - Resolved */
    status: TicketStatusEnumApi
}

export interface BulkUpdateStatusResponseApi {
    /** Number of tickets whose status actually changed. */
    updated: number
    /** UUIDs of the tickets whose status changed. */
    ids: string[]
}

/**
 * Variant of ``BulkUpdateTagsRequestSerializer`` for resources keyed by UUID (e.g. event definitions).
 */
export interface BulkUpdateTagsUUIDRequestApi {
    /**
     * List of object UUIDs to update tags on.
     * @maxItems 500
     */
    ids: string[]
    /** 'add' merges with existing tags, 'remove' deletes specific tags, 'set' replaces all tags.
     *
     * * `add` - add
     * * `remove` - remove
     * * `set` - set */
    action: BulkUpdateTagsActionEnumApi
    /**
     * Tag names to add, remove, or set (up to 100 per request, 255 characters each).
     * @maxItems 100
     * @items.maxLength 255
     */
    tags: string[]
}

export interface BulkUpdateTagsUUIDItemApi {
    /** UUID of the object whose tags were updated. */
    id: string
    /** The object's full tag list after the update. */
    tags: string[]
}

export interface BulkUpdateTagsUUIDErrorApi {
    /** UUID of the object that was skipped. */
    id: string
    /** Why the object was skipped, e.g. 'Not found or no edit access'. */
    reason: string
}

export interface BulkUpdateTagsUUIDResponseApi {
    /** Objects whose tags were successfully updated. */
    updated: BulkUpdateTagsUUIDItemApi[]
    /** Objects that were skipped, with a reason each. */
    skipped: BulkUpdateTagsUUIDErrorApi[]
}

export interface ComposeTicketApi {
    /** Recipient email address. */
    recipient_email: string
    /**
     * PostHog distinct_id to link the ticket to a person. Falls back to recipient_email.
     * @maxLength 400
     */
    recipient_distinct_id?: string
    /**
     * Email subject line.
     * @maxLength 500
     */
    email_subject?: string
    /**
     * ID of the support email channel to send from. Omit it to send from the team's default support channel.
     * @nullable
     */
    email_config_id?: string | null
    /**
     * Message content in markdown.
     * @maxLength 5000
     */
    message: string
    /** TipTap rich content JSON for formatted messages. Each image src must be the url of an image uploaded to this project. */
    rich_content?: unknown
    /**
     * Tags to apply to the new ticket, e.g. to mark its source. Each is normalized (lowercased, trimmed). Up to 100.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
}

export interface ComposeTicketResponseApi {
    /** Created ticket UUID. */
    id: string
    /** Human-readable ticket number. */
    ticket_number: number
}

export interface ExternalIssueSearchResultApi {
    /** The issue's identifier in the tracker. */
    id: string
    /** The issue title. */
    title: string
    /** Link to the issue in the tracker. */
    url: string
    /** Pass this as existing_issue to link the issue. */
    external_context: ExternalIssueIdentifiersApi
}

export interface ExternalIssueSearchResponseApi {
    /** Matching issues, best match first. */
    results: ExternalIssueSearchResultApi[]
}

export interface SetupTestTicketApi {
    /**
     * First customer message of the test ticket. Defaults to a short sample message.
     * @maxLength 5000
     */
    message?: string
}

export interface TicketTagApi {
    /** Tag name, as it appears on tickets. */
    name: string
}

export interface PaginatedTicketTagListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TicketTagApi[]
}

export interface TicketUnreadCountResponseApi {
    /**
     * Unread messages across the non-resolved tickets the caller can see.
     * @minimum 0
     */
    count: number
}

/**
 * * `widget` - widget
 * * `email` - email
 * * `slack` - slack
 * * `teams` - teams
 * * `github` - github
 * * `all` - all
 */
export type TicketChannelFilterEnumApi = (typeof TicketChannelFilterEnumApi)[keyof typeof TicketChannelFilterEnumApi]

export const TicketChannelFilterEnumApi = {
    Widget: 'widget',
    Email: 'email',
    Slack: 'slack',
    Teams: 'teams',
    Github: 'github',
    All: 'all',
} as const

/**
 * * `breached` - breached
 * * `at-risk` - at-risk
 * * `on-track` - on-track
 * * `all` - all
 */
export type TicketSlaFilterEnumApi = (typeof TicketSlaFilterEnumApi)[keyof typeof TicketSlaFilterEnumApi]

export const TicketSlaFilterEnumApi = {
    Breached: 'breached',
    AtRisk: 'at-risk',
    OnTrack: 'on-track',
    All: 'all',
} as const

/**
 * * `persisted` - persisted
 * * `suggested` - suggested
 * * `escalated_with_findings` - escalated_with_findings
 * * `escalated_with_best` - escalated_with_best
 * * `escalated_no_reply` - escalated_no_reply
 * * `skipped_unactionable` - skipped_unactionable
 * * `skipped_team_replied` - skipped_team_replied
 * * `skipped_channel_excluded` - skipped_channel_excluded
 * * `blocked_unsafe` - blocked_unsafe
 * * `blocked_unsafe_reply` - blocked_unsafe_reply
 * * `clarified` - clarified
 * * `suggested_clarification` - suggested_clarification
 * * `in_progress` - in_progress
 */
export type AiTriageResultEnumApi = (typeof AiTriageResultEnumApi)[keyof typeof AiTriageResultEnumApi]

export const AiTriageResultEnumApi = {
    Persisted: 'persisted',
    Suggested: 'suggested',
    EscalatedWithFindings: 'escalated_with_findings',
    EscalatedWithBest: 'escalated_with_best',
    EscalatedNoReply: 'escalated_no_reply',
    SkippedUnactionable: 'skipped_unactionable',
    SkippedTeamReplied: 'skipped_team_replied',
    SkippedChannelExcluded: 'skipped_channel_excluded',
    BlockedUnsafe: 'blocked_unsafe',
    BlockedUnsafeReply: 'blocked_unsafe_reply',
    Clarified: 'clarified',
    SuggestedClarification: 'suggested_clarification',
    InProgress: 'in_progress',
} as const

/**
 * * `any` - any
 * * `all` - all
 */
export type TicketTagsMatchEnumApi = (typeof TicketTagsMatchEnumApi)[keyof typeof TicketTagsMatchEnumApi]

export const TicketTagsMatchEnumApi = {
    Any: 'any',
    All: 'all',
} as const

/**
 * * `1` - 1
 * * `-1` - -1
 */
export type TicketSortOrderEnumApi = (typeof TicketSortOrderEnumApi)[keyof typeof TicketSortOrderEnumApi]

export const TicketSortOrderEnumApi = {
    Number1: 1,
    NumberMinus1: -1,
} as const

export interface TicketViewSortingApi {
    /** Ticket column to sort by (updated_at, sla_due_at, snoozed_until, created_at, ticket_number). Unknown columns fall back to updated_at. */
    columnKey: string
    /** 1 for ascending, -1 for descending.
     *
     * * `1` - 1
     * * `-1` - -1 */
    order: TicketSortOrderEnumApi
}

export type TicketViewFiltersApiAssigneeItem =
    | 'me'
    | 'unassigned'
    | {
          type: 'user' | 'role'
          id: string | number
      }

/**
 * Canonical shape of a saved ticket view's filters. Every field is optional; an omitted
 * field (or an 'all' sentinel) leaves that dimension unfiltered.
 */
export interface TicketViewFiltersApi {
    /** Ticket statuses to include. Empty or omitted means all statuses. */
    status?: TicketStatusEnumApi[]
    /** Ticket priorities to include. Empty or omitted means all priorities. */
    priority?: TicketPriorityEnumApi[]
    /** Channel the ticket originated from. 'all' disables the filter.
     *
     * * `widget` - widget
     * * `email` - email
     * * `slack` - slack
     * * `teams` - teams
     * * `github` - github
     * * `all` - all */
    channel?: TicketChannelFilterEnumApi
    /** SLA state: 'breached' is past due, 'at-risk' is due within the next hour, 'on-track' has more than an hour remaining. 'all' disables the filter.
     *
     * * `breached` - breached
     * * `at-risk` - at-risk
     * * `on-track` - on-track
     * * `all` - all */
    sla?: TicketSlaFilterEnumApi
    /** AI triage outcomes to include. 'in_progress' matches tickets still being triaged. Valid values: persisted, suggested, escalated_with_findings, escalated_with_best, escalated_no_reply, skipped_unactionable, skipped_team_replied, skipped_channel_excluded, blocked_unsafe, blocked_unsafe_reply, clarified, suggested_clarification, in_progress. */
    aiTriageResult?: AiTriageResultEnumApi[]
    /** Assignees to match (any of): 'unassigned', 'me' (resolved to the requesting user), or an object with type ('user' or 'role') and id. Send a list. Views saved earlier can hold a single value instead of a list, or the value 'all'. Wrap a single value in a list, and replace 'all' with an empty list to apply no assignee filter. */
    assignee?: TicketViewFiltersApiAssigneeItem[]
    /** Tag names to match, combined according to tagsMatch. */
    tags?: string[]
    /** 'any' returns tickets with at least one of tags (OR); 'all' requires every tag (AND).
     *
     * * `any` - any
     * * `all` - all */
    tagsMatch?: TicketTagsMatchEnumApi
    /** Tickets carrying any of these tags are excluded. */
    tagsExclude?: string[]
    /**
     * Only include tickets updated on or after this date. Accepts absolute dates (2026-01-01) or relative ones (-7d). 'all' or null disables the bound.
     * @nullable
     */
    dateFrom?: string | null
    /**
     * Only include tickets updated on or before this date. Same format as dateFrom.
     * @nullable
     */
    dateTo?: string | null
    /** Sort order for the ticket list. */
    sorting?: TicketViewSortingApi | null
    /**
     * Free-text search. A numeric value matches a ticket number exactly; otherwise matches the customer's name or email, the email subject, or message content.
     * @maxLength 200
     */
    search?: string
}

export interface TicketViewApi {
    /** Internal UUID of the view. */
    readonly id: string
    /** Stable short identifier for the view. Use it to address the view in this API, to open it at /support/tickets?view=<short_id>, and as the `view` parameter when listing tickets. */
    readonly short_id: string
    /**
     * Display name of the view, as it appears in the ticket views list.
     * @maxLength 400
     */
    name: string
    /** Saved ticket filter criteria: status, priority, channel, sla, aiTriageResult, assignee, tags, tagsMatch, tagsExclude, dateFrom, dateTo, sorting, and search. */
    filters?: TicketViewFiltersApi
    /** When the view was created. */
    readonly created_at: string
    /** The user who created this view. */
    readonly created_by: UserBasicApi
    /** Whether the current user has favorited this view. Favorited views sort to the top of the list. Favorites are personal to each user. */
    is_favorited?: boolean
}

export interface PaginatedTicketViewListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TicketViewApi[]
}

export interface PatchedTicketViewApi {
    /** Internal UUID of the view. */
    readonly id?: string
    /** Stable short identifier for the view. Use it to address the view in this API, to open it at /support/tickets?view=<short_id>, and as the `view` parameter when listing tickets. */
    readonly short_id?: string
    /**
     * Display name of the view, as it appears in the ticket views list.
     * @maxLength 400
     */
    name?: string
    /** Saved ticket filter criteria: status, priority, channel, sla, aiTriageResult, assignee, tags, tagsMatch, tagsExclude, dateFrom, dateTo, sorting, and search. */
    filters?: TicketViewFiltersApi
    /** When the view was created. */
    readonly created_at?: string
    /** The user who created this view. */
    readonly created_by?: UserBasicApi
    /** Whether the current user has favorited this view. Favorited views sort to the top of the list. Favorites are personal to each user. */
    is_favorited?: boolean
}

export interface ZendeskImportStartApi {
    /**
     * Zendesk subdomain (e.g. 'acme' from acme.zendesk.com).
     * @maxLength 255
     */
    subdomain: string
    /** Zendesk agent email tied to the API token. */
    email_address: string
    /**
     * Zendesk API token with ticket read access.
     * @maxLength 500
     */
    api_token: string
    /**
     * Optional fallback email channel for tickets whose original Zendesk recipient doesn't match a configured support address (or isn't an email). Omit or null to leave those tickets without an email channel.
     * @nullable
     */
    default_email_channel_id?: string | null
}

export interface ZendeskImportJobApi {
    /** Unique identifier for the import job. */
    readonly id: string
    /** Current job state: pending, running, completed, or failed.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed */
    readonly status: ZendeskImportJobStatusEnumApi
    /**
     * Zendesk subdomain used for this import job.
     * @nullable
     */
    readonly subdomain: string | null
    /** Whether stored Zendesk credentials exist for this job (the token/email are never returned). */
    readonly has_credentials: boolean
    /** Total number of tickets discovered for import. */
    readonly total_tickets: number
    /** Number of tickets processed so far. */
    readonly processed_tickets: number
    /** Number of tickets successfully imported. */
    readonly imported_tickets: number
    /** Number of tickets skipped because they were already imported. */
    readonly skipped_tickets: number
    /** Number of tickets that failed to import. */
    readonly failed_tickets: number
    /**
     * When the import started running.
     * @nullable
     */
    readonly started_at: string | null
    /**
     * When the import reached a terminal state.
     * @nullable
     */
    readonly finished_at: string | null
    /**
     * Generic, user-safe error message when the job failed.
     * @nullable
     */
    readonly latest_error: string | null
    /** When the import job was created. */
    readonly created_at: string
    /** When the import job was last updated. */
    readonly updated_at: string
}

export interface ZendeskImportErrorApi {
    /** Human-readable error message. */
    detail: string
}

export type ConversationsEmailStatusRetrieveParams = {
    /**
     * Email channel kind to return. Defaults to support channels.
     *
     * * `support` - Support
     * * `customer_communication` - Customer communication
     * @minLength 1
     */
    kind?: ConversationsEmailStatusRetrieveKind
}

export type ConversationsEmailStatusRetrieveKind =
    (typeof ConversationsEmailStatusRetrieveKind)[keyof typeof ConversationsEmailStatusRetrieveKind]

export const ConversationsEmailStatusRetrieveKind = {
    Support: 'support',
    CustomerCommunication: 'customer_communication',
} as const

export type ConversationsMacrosListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type ConversationsTicketsListParams = {
    /**
     * Return only tickets the AI agent has handed to a teammate: the AI run is finished, the ticket is new or open, and no teammate has replied publicly since the run. Accepts a single reason or a comma-separated list. Valid values: `reply_ready`, `question_ready`, `needs_answer`.
     */
    ai_handoff?: string
    /**
     * Filter by AI triage outcome. Accepts a single value or a comma-separated list. Valid values: `persisted`, `suggested`, `escalated_with_findings`, `escalated_with_best`, `escalated_no_reply`, `skipped_unactionable`, `skipped_team_replied`, `skipped_channel_excluded`, `blocked_unsafe`, `blocked_unsafe_reply`, `clarified`, `suggested_clarification`, `in_progress`.
     */
    ai_triage_result?: string
    /**
     * Filter by assignee. Accepts a single value or a comma-separated list (matches any, max 100 entries). Each entry is `unassigned` (no assignee), `me` (the requesting user), `user:<user_id>`, or `role:<role_uuid>`, e.g. `assignee=unassigned,user:123`.
     */
    assignee?: string
    /**
     * Filter by the channel sub-type (e.g. `widget_embedded`, `slack_bot_mention`).
     */
    channel_detail?: ConversationsTicketsListChannelDetail
    /**
     * Filter by the channel the ticket originated from.
     */
    channel_source?: ConversationsTicketsListChannelSource
    /**
     * Only include tickets updated on or after this date. Accepts absolute dates (`2026-01-01`) or relative ones (`-7d`, `-1mStart`). Pass `all` to disable the filter.
     */
    date_from?: string
    /**
     * Only include tickets updated on or before this date. Same format as `date_from`.
     */
    date_to?: string
    /**
     * Comma-separated list of person `distinct_id`s to filter by (max 100).
     */
    distinct_ids?: string
    /**
     * Comma-separated list of email addresses to filter by, matched case-insensitively against `email_from` (max 100). When combined with `distinct_ids`, tickets matching either the distinct_ids or the emails are returned (OR).
     */
    emails?: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Sort order. Prefix with `-` for descending. Defaults to `-updated_at`.
     */
    order_by?: string
    /**
     * Filter by priority. Accepts a single value or a comma-separated list (e.g. `medium,high`). Valid values: `low`, `medium`, `high`, `critical`.
     */
    priority?: string
    /**
     * Free-text search. A numeric value (optionally prefixed with `#`) matches a ticket number exactly; otherwise matches against the customer's name or email, the email subject, or message content (case-insensitive, partial match).
     */
    search?: string
    /**
     * Filter by SLA state. `breached` = past `sla_due_at`, `at-risk` = due within the next hour, `on-track` = more than an hour remaining.
     */
    sla?: ConversationsTicketsListSla
    /**
     * Filter by snooze state: `true` returns only snoozed tickets, `false` only non-snoozed.
     */
    snoozed?: boolean
    /**
     * Filter by status. Accepts a single value or a comma-separated list (e.g. `new,open,pending`). Valid values: `new`, `open`, `pending`, `on_hold`, `resolved`.
     */
    status?: string
    /**
     * JSON-encoded array of tag names; returns tickets with ANY of them (OR), e.g. `["billing","urgent"]`.
     */
    tags?: string
    /**
     * JSON-encoded array of tag names; returns tickets that have ALL of them (AND), e.g. `["billing","urgent"]`.
     */
    tags_all?: string
    /**
     * JSON-encoded array of tag names; returns tickets that have NONE of them (NOT), e.g. `["escalated"]`.
     */
    tags_exclude?: string
    /**
     * Apply a saved ticket view's filters by its `short_id` (list views via the `conversations/views` endpoint). Any filter param passed explicitly overrides the view's saved value for that dimension. Returns 400 if no view matches.
     */
    view?: string
}

export type ConversationsTicketsListChannelDetail =
    (typeof ConversationsTicketsListChannelDetail)[keyof typeof ConversationsTicketsListChannelDetail]

export const ConversationsTicketsListChannelDetail = {
    GithubIssue: 'github_issue',
    SlackBotMention: 'slack_bot_mention',
    SlackChannelMessage: 'slack_channel_message',
    SlackEmojiReaction: 'slack_emoji_reaction',
    TeamsBotMention: 'teams_bot_mention',
    TeamsChannelMessage: 'teams_channel_message',
    WidgetApi: 'widget_api',
    WidgetEmbedded: 'widget_embedded',
} as const

export type ConversationsTicketsListChannelSource =
    (typeof ConversationsTicketsListChannelSource)[keyof typeof ConversationsTicketsListChannelSource]

export const ConversationsTicketsListChannelSource = {
    Email: 'email',
    Github: 'github',
    Slack: 'slack',
    Teams: 'teams',
    Widget: 'widget',
} as const

export type ConversationsTicketsListSla = (typeof ConversationsTicketsListSla)[keyof typeof ConversationsTicketsListSla]

export const ConversationsTicketsListSla = {
    AtRisk: 'at-risk',
    Breached: 'breached',
    OnTrack: 'on-track',
} as const

export type ConversationsTicketsAttachmentsCreateBody = {
    /** File to attach. Must be under 20 MiB. */
    file: Blob
}

export type ConversationsTicketsMessagesListParams = {
    /**
     * Number of results to return per page.
     * @maximum 200
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type ConversationsTicketsAiHandoffCountsRetrieveParams = {
    /**
     * Filter by assignee. Accepts a single value or a comma-separated list (matches any, max 100 entries). Each entry is `unassigned` (no assignee), `me` (the requesting user), `user:<user_id>`, or `role:<role_uuid>`, e.g. `assignee=unassigned,user:123`.
     */
    assignee?: string
    /**
     * Filter by the channel the ticket originated from.
     */
    channel_source?: ConversationsTicketsAiHandoffCountsRetrieveChannelSource
    /**
     * Filter by priority. Accepts a single value or a comma-separated list (e.g. `medium,high`). Valid values: `low`, `medium`, `high`, `critical`.
     */
    priority?: string
    /**
     * Free-text search. A numeric value (optionally prefixed with `#`) matches a ticket number exactly; otherwise matches against the customer's name or email, the email subject, or message content (case-insensitive, partial match).
     */
    search?: string
}

export type ConversationsTicketsAiHandoffCountsRetrieveChannelSource =
    (typeof ConversationsTicketsAiHandoffCountsRetrieveChannelSource)[keyof typeof ConversationsTicketsAiHandoffCountsRetrieveChannelSource]

export const ConversationsTicketsAiHandoffCountsRetrieveChannelSource = {
    Email: 'email',
    Github: 'github',
    Slack: 'slack',
    Teams: 'teams',
    Widget: 'widget',
} as const

export type ConversationsTicketsExternalIssueSearchRetrieveParams = {
    /**
     * ID of the integration to search.
     */
    integration_id: number
    /**
     * GitHub only, and required there: the repository name to search, without the owner.
     * @minLength 1
     * @maxLength 100
     */
    repository?: string
    /**
     * Text or issue identifier to search for.
     * @maxLength 200
     */
    search?: string
}

export type ConversationsTicketsTagsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only return tags whose name contains this text (case-insensitive).
     */
    search?: string
}

export type ConversationsViewsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}
