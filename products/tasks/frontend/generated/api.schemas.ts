/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface LegacyDesktopAccessResponseApi {
    /** Whether the current project can use PostHog Desktop. */
    has_access: boolean
    /** Whether the independent Loops feature is enabled. */
    has_loops_access: boolean
}

/**
 * * `startup_plan` - startup_plan
 * * `prepaid_credits` - prepaid_credits
 */
export type DesktopAccessReasonEnumApi = (typeof DesktopAccessReasonEnumApi)[keyof typeof DesktopAccessReasonEnumApi]

export const DesktopAccessReasonEnumApi = {
    StartupPlan: 'startup_plan',
    PrepaidCredits: 'prepaid_credits',
} as const

/**
 * * `burst` - burst
 * * `sustained` - sustained
 */
export type LimitTypeEnumApi = (typeof LimitTypeEnumApi)[keyof typeof LimitTypeEnumApi]

export const LimitTypeEnumApi = {
    Burst: 'burst',
    Sustained: 'sustained',
} as const

export interface TaskRunErrorResponseApi {
    /** Message ID to reuse as the JSON-RPC id when retrying delivery */
    id?: unknown
    /** Human-readable validation error */
    detail?: string
    /** Human-readable error message */
    error?: string
    /** Machine-readable error type */
    type?: string
    /** Machine-readable error code */
    code?: string
    /** After confirmed warm startup nondelivery, echo this token in X-PostHog-Warm-Retry to retry the same run and message within 60 seconds. */
    retry_token?: string
    /** Why PostHog Desktop access was denied, when applicable.
     *
     * * `startup_plan` - startup_plan
     * * `prepaid_credits` - prepaid_credits */
    reason?: DesktopAccessReasonEnumApi
    /** Request field associated with the error */
    attr?: string
    /** Artifact ids that could not be resolved for the run */
    missing_artifact_ids?: string[]
    /** Which usage limit was hit on a rate_limited error: 'burst' (daily) or 'sustained' (monthly)
     *
     * * `burst` - burst
     * * `sustained` - sustained */
    limit_type?: LimitTypeEnumApi
    /** ISO 8601 timestamp when the hit usage limit resets, when known */
    reset_at?: string
    /** Whether the team is on a Pro plan (drives the upgrade-prompt copy) */
    is_pro?: boolean
}

export interface ComputeRateCardApi {
    /** Stable identifier for this rate card. */
    version: string
    /** Time when this rate card became effective. */
    effective_at: string
    /**
     * Time when this rate card stopped applying, or null while it remains current.
     * @nullable
     */
    expires_at: string | null
    /** USD charged per CPU core-second as an exact decimal string. */
    cpu_core_second_usd: string
    /** USD charged per GiB-second of memory as an exact decimal string. */
    memory_gib_second_usd: string
}

export interface SandboxComputePricingApi {
    /** Currently effective sandbox compute rate card, or null before pricing is published. */
    current: ComputeRateCardApi | null
    /** Expired sandbox compute rate cards, newest first. */
    history: ComputeRateCardApi[]
}

export interface DesktopAccessResponseApi {
    /** Whether the selected project can use PostHog Desktop. */
    allowed: boolean
    /** Why Desktop access is blocked, or null when access is allowed.
     *
     * * `startup_plan` - startup_plan
     * * `prepaid_credits` - prepaid_credits */
    reason: DesktopAccessReasonEnumApi | null
}

export interface DesktopBetaTermsAcceptanceDTOApi {
    /** Whether the organization has accepted the PostHog Desktop beta terms. */
    readonly is_desktop_beta_terms_accepted: boolean
}

/**
 * @nullable
 */
export type TaskUserBasicInfoApiHedgehogConfig = { [key: string]: unknown } | null

/**
 * Response shape for a task creator, mirroring core ``UserBasicSerializer`` output.
 */
export interface TaskUserBasicInfoApi {
    id: number
    uuid: string
    distinct_id: string
    first_name: string
    last_name: string
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    hedgehog_config?: TaskUserBasicInfoApiHedgehogConfig
    /** @nullable */
    role_at_organization?: string | null
}

export type SandboxCustomImageDTOApiSpec = { [key: string]: unknown }

export type SandboxCustomImageDTOApiScanResult = { [key: string]: unknown }

/**
 * Detail response for a custom sandbox base image.
 */
export interface SandboxCustomImageDTOApi {
    id: string
    name: string
    description: string
    repository?: string
    private?: boolean
    status: string
    version: number
    modal_image_name: string
    spec?: SandboxCustomImageDTOApiSpec
    spec_yaml?: string
    scan_result?: SandboxCustomImageDTOApiScanResult
    build_log?: string
    error: string
    /** @nullable */
    builder_task_id?: string | null
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
}

export interface PaginatedSandboxCustomImageDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SandboxCustomImageDTOApi[]
}

/**
 * Request body for creating a custom sandbox base image.
 */
export interface SandboxCustomImageWriteApi {
    /**
     * Display name for the custom image.
     * @maxLength 255
     */
    name: string
    /** What should go into the image; seeds the image-builder agent conversation. */
    description?: string
    /**
     * Optional 'org/repo' the builder session clones so it can verify the image brings up that repository's dependencies.
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
    /** If true, only you can see and use this image; otherwise the whole team can. */
    private?: boolean
}

/**
 * Request body for renaming / re-describing a custom sandbox base image.
 */
export interface PatchedSandboxCustomImageUpdateApi {
    /**
     * New display name for the custom image. Omit to leave unchanged.
     * @minLength 1
     * @maxLength 255
     */
    name?: string
    /** New description. Omit to leave unchanged; pass an empty string to clear it. */
    description?: string
}

/**
 * Request body for scanning and building a custom sandbox base image.
 */
export interface SandboxCustomImageBuildApi {
    /**
     * Image spec YAML to build. When omitted, the spec is read from the builder agent's live sandbox.
     * @nullable
     */
    spec_yaml?: string | null
}

/**
 * A sandbox environment, as returned by list, detail, create and update.
 */
export interface SandboxEnvironmentDTOApi {
    id: string
    name: string
    network_access_level: string
    allowed_domains?: string[]
    include_default_domains: boolean
    repositories?: string[]
    /** Whether any environment variables are set on this environment. */
    has_environment_variables?: boolean
    /** Names of the environment variables that are set, sorted. Values are write-only and never returned. */
    environment_variable_keys?: string[]
    private: boolean
    internal: boolean
    effective_domains?: string[]
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    custom_image_id?: string | null
    /** @nullable */
    custom_image_name?: string | null
    /** @nullable */
    custom_image_status?: string | null
}

export interface PaginatedSandboxEnvironmentDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SandboxEnvironmentDTOApi[]
}

/**
 * * `trusted` - Trusted
 * * `full` - Full
 * * `custom` - Custom
 */
export type SandboxEnvironmentNetworkAccessLevelEnumApi =
    (typeof SandboxEnvironmentNetworkAccessLevelEnumApi)[keyof typeof SandboxEnvironmentNetworkAccessLevelEnumApi]

export const SandboxEnvironmentNetworkAccessLevelEnumApi = {
    Trusted: 'trusted',
    Full: 'full',
    Custom: 'custom',
} as const

/**
 * Request body for creating or updating a sandbox environment.
 */
export interface SandboxEnvironmentWriteApi {
    /**
     * Display name for the environment.
     * @maxLength 255
     */
    name: string
    /** Network access policy: trusted (default allowlist), full (unrestricted), or custom.
     *
     * * `trusted` - Trusted
     * * `full` - Full
     * * `custom` - Custom */
    network_access_level?: SandboxEnvironmentNetworkAccessLevelEnumApi
    /**
     * Allowed domains for custom network access.
     * @maxItems 100
     * @items.maxLength 255
     */
    allowed_domains?: string[]
    /** Whether to include default trusted domains (GitHub, npm, PyPI). */
    include_default_domains?: boolean
    /**
     * Repositories this environment applies to (format: org/repo).
     * @items.maxLength 255
     */
    repositories?: string[]
    /** Encrypted environment variables (write-only, never returned in responses). */
    environment_variables?: unknown
    /** If true, only the creator can see this environment; otherwise the whole team can. */
    private?: boolean
    /**
     * Custom base image for this environment's sandboxes (Modal VM runtime only); null uses the default base.
     * @nullable
     */
    custom_image_id?: string | null
}

/**
 * Request body for creating or updating a sandbox environment.
 */
export interface PatchedSandboxEnvironmentWriteApi {
    /**
     * Display name for the environment.
     * @maxLength 255
     */
    name?: string
    /** Network access policy: trusted (default allowlist), full (unrestricted), or custom.
     *
     * * `trusted` - Trusted
     * * `full` - Full
     * * `custom` - Custom */
    network_access_level?: SandboxEnvironmentNetworkAccessLevelEnumApi
    /**
     * Allowed domains for custom network access.
     * @maxItems 100
     * @items.maxLength 255
     */
    allowed_domains?: string[]
    /** Whether to include default trusted domains (GitHub, npm, PyPI). */
    include_default_domains?: boolean
    /**
     * Repositories this environment applies to (format: org/repo).
     * @items.maxLength 255
     */
    repositories?: string[]
    /** Encrypted environment variables (write-only, never returned in responses). */
    environment_variables?: unknown
    /** If true, only the creator can see this environment; otherwise the whole team can. */
    private?: boolean
    /**
     * Custom base image for this environment's sandboxes (Modal VM runtime only); null uses the default base.
     * @nullable
     */
    custom_image_id?: string | null
}

/**
 * * `awaiting_input` - awaiting_input
 * * `completed` - completed
 * * `mention` - mention
 * * `thread_reply` - thread_reply
 * * `owned_item_comment` - owned_item_comment
 * * `message` - message
 * * `created` - created
 */
export type ActivityKindEnumApi = (typeof ActivityKindEnumApi)[keyof typeof ActivityKindEnumApi]

export const ActivityKindEnumApi = {
    AwaitingInput: 'awaiting_input',
    Completed: 'completed',
    Mention: 'mention',
    ThreadReply: 'thread_reply',
    OwnedItemComment: 'owned_item_comment',
    Message: 'message',
    Created: 'created',
} as const

/**
 * Response shape for one task in the requester's activity feed (one row per task).
 */
export interface TaskActivityDTOApi {
    id: string
    /** @nullable */
    task_id: string | null
    task_title: string
    /** @nullable */
    channel_id: string | null
    /** @nullable */
    channel_name: string | null
    activity_at: string
    /** What the latest activity on this task was: an agent run waiting on the requester (awaiting_input), a completed run (completed), someone @-mentioning them (mention), a comment-thread reply (thread_reply), a comment on their item (owned_item_comment), a task-thread reply (message), or their creating the task (created).
     *
     * * `awaiting_input` - awaiting_input
     * * `completed` - completed
     * * `mention` - mention
     * * `thread_reply` - thread_reply
     * * `owned_item_comment` - owned_item_comment
     * * `message` - message
     * * `created` - created */
    activity_kind: ActivityKindEnumApi
    /** Content of the thread message or resource comment tied to the latest activity. */
    snippet: string
    /** Author of the thread message tied to the latest activity, when one applies. */
    latest_author?: TaskUserBasicInfoApi | null
    /** @nullable */
    latest_message_id?: string | null
    /** @nullable */
    latest_comment_id?: string | null
    /** @nullable */
    latest_comment_scope?: string | null
    /** @nullable */
    latest_comment_item_id?: string | null
    /** Whether the requester has yet to see this activity. Activity they caused themselves is never unread. */
    is_unread: boolean
}

/**
 * A page of the requester's activity feed, plus the unread total across the whole feed.
 */
export interface TaskActivityPageDTOApi {
    /** Tasks with activity, most recent first. */
    results: TaskActivityDTOApi[]
    /** Unread tasks across the requester's whole feed, not just this page. Backs the sidebar badge. */
    unread_count: number
    /**
     * Activity timestamp to pass as before for the next page, or null on the final page.
     * @nullable
     */
    next_before?: string | null
    /**
     * Activity ID to pass as before_id for the next page, or null on the final page.
     * @nullable
     */
    next_before_id?: string | null
    /**
     * URL of the next page, with before and before_id set, or null on the final page.
     * @nullable
     */
    readonly next: string | null
    /**
     * Always null: the feed pages forward only.
     * @nullable
     */
    readonly previous: string | null
}

export interface TaskActivityReadMarkerApi {
    /**
     * Task whose displayed activity should be marked read. Optional when activity_id is set.
     * @nullable
     */
    task_id?: string | null
    /**
     * Comment activity row to mark read. Omit for collapsed task activity.
     * @nullable
     */
    activity_id?: string | null
    /** Mark activity at or before this timestamp read without clearing newer activity. */
    seen_before: string
}

/**
 * Request body for clearing the unread flag on specific tasks.
 */
export interface TaskActivityMarkReadApi {
    /**
     * Displayed task activities to mark read if they have not changed.
     * @maxItems 500
     */
    activities: TaskActivityReadMarkerApi[]
}

export interface TaskActivityMarkReadResponseApi {
    /** How many feed rows changed from unread to read. */
    marked_read: number
    /** The requester's remaining unread total after the update. */
    unread_count: number
}

/**
 * * `personal` - Personal
 * * `general` - General
 */
export type ChannelSystemRoleEnumApi = (typeof ChannelSystemRoleEnumApi)[keyof typeof ChannelSystemRoleEnumApi]

export const ChannelSystemRoleEnumApi = {
    Personal: 'personal',
    General: 'general',
} as const

/**
 * Response shape for a task channel, read from a frozen ``ChannelDTO``.
 */
export interface ChannelDTOApi {
    id: string
    name: string
    channel_type: string
    /** @nullable */
    github_integration: number | null
    repositories: string[]
    /** @nullable */
    auto_archive_after_days: number | null
    created_at: string
    created_by?: TaskUserBasicInfoApi | null
    starred?: boolean
    /** Identifies this channel as one of the two system-provisioned spaces ('personal' for the user's own #me space, 'general' for the team's shared #general space). Null for an ordinary channel.
     *
     * * `personal` - Personal
     * * `general` - General */
    readonly system_role: ChannelSystemRoleEnumApi | null
}

export interface ChannelPageApi {
    /** Number of channels the requester can access. */
    count: number
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    next: string | null
    /**
     * URL of the previous page, or null on the first page.
     * @nullable
     */
    previous: string | null
    /** Channels on this page. */
    results: ChannelDTOApi[]
}

export type ChannelListResponseApi = ChannelDTOApi[] | ChannelPageApi

/**
 * * `public` - public
 * * `private` - private
 */
export type TaskChannelWriteTypeEnumApi = (typeof TaskChannelWriteTypeEnumApi)[keyof typeof TaskChannelWriteTypeEnumApi]

export const TaskChannelWriteTypeEnumApi = {
    Public: 'public',
    Private: 'private',
} as const

export interface ChannelWriteApi {
    /**
     * Channel name, shown as #<name>. Uses lowercase letters and hyphens.
     * @maxLength 128
     */
    name: string
    /** Use 'public' for access by all project members. Use 'private' for access by channel members only. Defaults to 'public'. This endpoint cannot create personal #me spaces.
     *
     * * `public` - public
     * * `private` - private */
    channel_type?: TaskChannelWriteTypeEnumApi
    /**
     * User IDs to add to a private channel. The requester is always a member. The endpoint ignores this field for public channels and skips users without project access.
     * @maxItems 100
     */
    member_ids?: number[]
    /** Star a new channel for the requester. This field does not change stars on an existing channel. */
    star?: boolean
}

export type ChannelFeedMessageDTOApiPayload = { [key: string]: unknown }

/**
 * Response shape for one system announcement in a channel's feed.
 */
export interface ChannelFeedMessageDTOApi {
    id: string
    channel: string
    author?: TaskUserBasicInfoApi | null
    author_kind: string
    event: string
    payload: ChannelFeedMessageDTOApiPayload
    content: string
    created_at: string
}

export interface PaginatedChannelFeedMessageDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ChannelFeedMessageDTOApi[]
}

/**
 * * `context_created` - context_created
 * * `context_md_building` - context_md_building
 */
export type EventEnumApi = (typeof EventEnumApi)[keyof typeof EventEnumApi]

export const EventEnumApi = {
    ContextCreated: 'context_created',
    ContextMdBuilding: 'context_md_building',
} as const

/**
 * Request body for posting a system announcement into a channel's feed.
 */
export interface ChannelFeedMessageWriteApi {
    /** Lifecycle event key.
     *
     * * `context_created` - context_created
     * * `context_md_building` - context_md_building */
    event: EventEnumApi
    /** Structured event data, e.g. {"context_name": "mobile"}. At most 8 KB of JSON. */
    payload?: unknown
    /** Optional explicit timestamp (within 10 minutes of now), so a client can order a burst of announcements. */
    created_at?: string
}

export interface PatchedChannelUpdateApi {
    /**
     * Channel name, rendered as #<name>. Normalized to lowercase-dashed.
     * @maxLength 128
     */
    name?: string
    /**
     * Team GitHub integration used for repositories linked to this channel.
     * @nullable
     */
    github_integration?: number | null
    /**
     * GitHub repositories inherited by new tasks in this channel.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Days of inactivity before tasks in this channel are archived. Accepts 1 through 365. Null disables automatic archiving.
     * @minimum 1
     * @maximum 365
     * @nullable
     */
    auto_archive_after_days?: number | null
    /** Switch a shared space between 'public' and 'private'. Making a space private keeps only the creator and the requester as members. Making it public removes its member list. Personal #me spaces cannot change.
     *
     * * `public` - public
     * * `private` - private */
    channel_type?: TaskChannelWriteTypeEnumApi
}

export interface ChannelDeleteConflictApi {
    /** Why the space cannot be deleted. */
    detail: string
}

/**
 * The task currently generating this channel's CONTEXT.md, or null.
 */
export interface ChannelContextGenerationApi {
    /** @nullable */
    task_id: string | null
}

/**
 * Response shape for a channel's CONTEXT.md instructions version.
 */
export interface ChannelInstructionsDTOApi {
    channel: string
    content: string
    version: number
    /** @nullable */
    created_at?: string | null
    created_by?: TaskUserBasicInfoApi | null
}

/**
 * Request body for publishing a new instructions version.
 */
export interface ChannelInstructionsWriteApi {
    /**
     * The complete markdown instructions (CONTEXT.md) for the channel.
     * @maxLength 100000
     */
    content: string
    /**
     * Optimistic-concurrency guard: the version the edit is based on (0 for a channel with no instructions yet). A stale base is rejected with 409; omit to publish unguarded.
     * @minimum 0
     * @nullable
     */
    base_version?: number | null
}

/**
 * Request body for publishing a new instructions version.
 */
export interface PatchedChannelInstructionsWriteApi {
    /**
     * The complete markdown instructions (CONTEXT.md) for the channel.
     * @maxLength 100000
     */
    content?: string
    /**
     * Optimistic-concurrency guard: the version the edit is based on (0 for a channel with no instructions yet). A stale base is rejected with 409; omit to publish unguarded.
     * @minimum 0
     * @nullable
     */
    base_version?: number | null
}

export interface PaginatedChannelInstructionsDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ChannelInstructionsDTOApi[]
}

export interface ChannelMembersWriteApi {
    /**
     * Required list of member user IDs. This list replaces the current members. The creator remains a member. Send an empty list to remove all other members. Each submitted user must have project access.
     * @maxItems 100
     */
    user_ids: number[]
}

/**
 * * `goal` - Goal
 * * `feature` - Feature
 */
export type SpaceSetupKindEnumApi = (typeof SpaceSetupKindEnumApi)[keyof typeof SpaceSetupKindEnumApi]

export const SpaceSetupKindEnumApi = {
    Goal: 'goal',
    Feature: 'feature',
} as const

/**
 * * `day` - Day
 * * `week` - Week
 * * `month` - Month
 */
export type CalendarUnitEnumApi = (typeof CalendarUnitEnumApi)[keyof typeof CalendarUnitEnumApi]

export const CalendarUnitEnumApi = {
    Day: 'day',
    Week: 'week',
    Month: 'month',
} as const

/**
 * * `at_least` - At least
 * * `at_most` - At most
 */
export type SpaceGoalDirectionEnumApi = (typeof SpaceGoalDirectionEnumApi)[keyof typeof SpaceGoalDirectionEnumApi]

export const SpaceGoalDirectionEnumApi = {
    AtLeast: 'at_least',
    AtMost: 'at_most',
} as const

/**
 * The metric a goal space should move.
 */
export interface SpaceGoalWriteApi {
    /**
     * The goal in one or two sentences, e.g. 'Increase the weekly activation rate'.
     * @maxLength 2000
     */
    statement: string
    /** How often the metric is measured.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period?: CalendarUnitEnumApi
    /** Whether the target is a floor ('at_least') or a ceiling ('at_most').
     *
     * * `at_least` - At least
     * * `at_most` - At most */
    direction?: SpaceGoalDirectionEnumApi
    /**
     * Target value as typed, e.g. '20%' or '1500'.
     * @maxLength 64
     * @nullable
     */
    target?: string | null
    /**
     * Date the target should be reached.
     * @nullable
     */
    deadline?: string | null
    /**
     * Short id of an existing insight that measures the goal, when there is one.
     * @maxLength 64
     * @nullable
     */
    insight_short_id?: string | null
}

/**
 * The feature a feature space is set up around.
 */
export interface SpaceFeatureWriteApi {
    /**
     * Feature name as people call it.
     * @maxLength 200
     */
    name: string
    /**
     * What the feature does, in a sentence.
     * @maxLength 2000
     */
    description?: string
    /**
     * Key of the feature flag that gates it, if any.
     * @maxLength 400
     * @nullable
     */
    flag_key?: string | null
}

/**
 * Request body for starting the task that sets a space up for a goal or a feature.
 */
export interface ChannelSetupWriteApi {
    /** What the space is set up for.
     *
     * * `goal` - Goal
     * * `feature` - Feature */
    kind: SpaceSetupKindEnumApi
    /** Required when kind is 'goal'. */
    goal?: SpaceGoalWriteApi
    /** Required when kind is 'feature'. */
    feature?: SpaceFeatureWriteApi
    /**
     * Repository the loops work in, as 'owner/name'. Defaults to the channel's first repository.
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
}

/**
 * The setup task that was started for the channel.
 */
export interface SpaceSetupStartedDTOApi {
    task_id: string
}

/**
 * Request body for starring/unstarring a channel for the requesting user.
 */
export interface ChannelStarWriteApi {
    starred: boolean
}

/**
 * The people who own at least one task or canvas in a channel.
 */
export interface ChannelContributorsDTOApi {
    /** The channel these people worked in. */
    channel: string
    /** Everyone who owns at least one task or canvas in the channel, most recently active first. Deleted tasks and canvases do not count. */
    people: TaskUserBasicInfoApi[]
}

/**
 * The first-run session that was started for the requester.
 */
export interface OnboardingSessionApi {
    /** The agent session opened in the team's #general space. */
    task_id: string
}

export interface OnboardingSessionTestApi {
    /**
     * Optional LLM model identifier for the test session. Omit to use the plan default.
     * @maxLength 255
     * @nullable
     */
    model?: string | null
    /**
     * Company domain to research. Blank simulates a personal email address.
     * @maxLength 253
     */
    company_domain?: string
    /** Whether the user is joining an organization that already has shared context. */
    joining_existing_organization?: boolean
    /** Whether the project has ingested events. */
    has_events?: boolean
    /**
     * Number of findings waiting in #general.
     * @minimum 0
     * @maximum 10000
     */
    signal_reports_waiting?: number
    /**
     * Display names of other Desktop users in the organization.
     * @maxItems 25
     * @items.maxLength 100
     */
    other_members?: string[]
    /**
     * Signal sources that were already enabled.
     * @maxItems 25
     * @items.maxLength 100
     */
    sources_enabled?: string[]
    /**
     * Signal sources the onboarding flow is watching.
     * @maxItems 25
     * @items.maxLength 100
     */
    sources_watching?: string[]
    /** Whether onboarding enabled any signal sources. */
    sources_newly_enabled?: boolean
}

/**
 * The first-run session that was started for the requester.
 */
export interface OnboardingSessionTestResponseApi {
    /** The agent session opened in the team's #general space. */
    task_id: string
    /** The requester's personal space containing the session. */
    channel_id: string
}

/**
 * The requester's default channels, plus whether this call is what created them.
 */
export interface ProvisionedChannelsApi {
    /** The full channel list after provisioning, same shape as the list endpoint. */
    channels: ChannelDTOApi[]
    /** Whether this call created the requester's personal #me channel. */
    personal_created: boolean
    /** Whether this call created the team's shared #general channel. True only for the first user to provision it, so clients can branch first-user setup on it. */
    general_created: boolean
}

export interface TeachingCanvasApi {
    /** The teaching canvas that was resolved or created. */
    canvas_id: string
    /** The requester's personal space containing the canvas. */
    channel_id: string
}

/**
 * Response shape for one @-mention of the requester in a task's thread.
 */
export interface TaskMentionDTOApi {
    id: string
    message_id: string
    task_id: string
    task_title: string
    /** @nullable */
    channel_id: string | null
    /** @nullable */
    channel_name: string | null
    author?: TaskUserBasicInfoApi | null
    content: string
    created_at: string
}

export interface PaginatedTaskMentionDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TaskMentionDTOApi[]
}

/**
 * * `acp` - ACP
 * * `pi` - Pi
 */
export type TaskRuntimeEnumApi = (typeof TaskRuntimeEnumApi)[keyof typeof TaskRuntimeEnumApi]

export const TaskRuntimeEnumApi = {
    Acp: 'acp',
    Pi: 'pi',
} as const

/**
 * * `claude` - claude
 * * `codex` - codex
 */
export type RuntimeAdapterEnumApi = (typeof RuntimeAdapterEnumApi)[keyof typeof RuntimeAdapterEnumApi]

export const RuntimeAdapterEnumApi = {
    Claude: 'claude',
    Codex: 'codex',
} as const

/**
 * * `anthropic` - anthropic
 * * `openai` - openai
 */
export type TaskRunDetailDTOProviderEnumApi =
    (typeof TaskRunDetailDTOProviderEnumApi)[keyof typeof TaskRunDetailDTOProviderEnumApi]

export const TaskRunDetailDTOProviderEnumApi = {
    Anthropic: 'anthropic',
    Openai: 'openai',
} as const

/**
 * * `off` - off
 * * `minimal` - minimal
 * * `low` - low
 * * `medium` - medium
 * * `high` - high
 * * `xhigh` - xhigh
 * * `max` - max
 * * `ultracode` - ultracode
 */
export type TaskRunReasoningEffortEnumApi =
    (typeof TaskRunReasoningEffortEnumApi)[keyof typeof TaskRunReasoningEffortEnumApi]

export const TaskRunReasoningEffortEnumApi = {
    Off: 'off',
    Minimal: 'minimal',
    Low: 'low',
    Medium: 'medium',
    High: 'high',
    Xhigh: 'xhigh',
    Max: 'max',
    Ultracode: 'ultracode',
} as const

/**
 * * `user` - user
 * * `repo` - repo
 * * `marketplace` - marketplace
 * * `codex` - codex
 */
export type SkillSourceEnumApi = (typeof SkillSourceEnumApi)[keyof typeof SkillSourceEnumApi]

export const SkillSourceEnumApi = {
    User: 'user',
    Repo: 'repo',
    Marketplace: 'marketplace',
    Codex: 'codex',
} as const

/**
 * * `zip` - zip
 */
export type BundleFormatEnumApi = (typeof BundleFormatEnumApi)[keyof typeof BundleFormatEnumApi]

export const BundleFormatEnumApi = {
    Zip: 'zip',
} as const

export interface TaskRunSkillBundleMetadataApi {
    /**
     * Name of the local skill included in a skill_bundle artifact.
     * @maxLength 255
     */
    skill_name: string
    /** Local source for the uploaded skill bundle, such as user or repo.
     *
     * * `user` - user
     * * `repo` - repo
     * * `marketplace` - marketplace
     * * `codex` - codex */
    skill_source: SkillSourceEnumApi
    /**
     * SHA-256 hex digest of the uploaded skill bundle bytes.
     * @pattern ^[a-f0-9]{64}$
     */
    content_sha256: string
    /** Archive format used for the local skill bundle.
     *
     * * `zip` - zip */
    bundle_format: BundleFormatEnumApi
    /**
     * Version of the local skill bundle metadata schema.
     * @minimum 1
     */
    schema_version: number
}

/**
 * * `posthog_object` - posthog_object
 */
export type ReferenceTypeEnumApi = (typeof ReferenceTypeEnumApi)[keyof typeof ReferenceTypeEnumApi]

export const ReferenceTypeEnumApi = {
    PosthogObject: 'posthog_object',
} as const

/**
 * * `insight` - insight
 * * `hogql` - hogql
 * * `dashboard` - dashboard
 * * `error` - error
 * * `replay` - replay
 * * `flag` - flag
 * * `experiment` - experiment
 * * `survey` - survey
 * * `ticket` - ticket
 * * `report` - report
 * * `trace` - trace
 * * `eval` - eval
 * * `event` - event
 * * `cohort` - cohort
 * * `action` - action
 * * `person` - person
 */
export type ObjectKindEnumApi = (typeof ObjectKindEnumApi)[keyof typeof ObjectKindEnumApi]

export const ObjectKindEnumApi = {
    Insight: 'insight',
    Hogql: 'hogql',
    Dashboard: 'dashboard',
    Error: 'error',
    Replay: 'replay',
    Flag: 'flag',
    Experiment: 'experiment',
    Survey: 'survey',
    Ticket: 'ticket',
    Report: 'report',
    Trace: 'trace',
    Eval: 'eval',
    Event: 'event',
    Cohort: 'cohort',
    Action: 'action',
    Person: 'person',
} as const

export interface TaskRunPostHogReferenceMetadataApi {
    /** Reference metadata type. posthog_object identifies a live PostHog object.
     *
     * * `posthog_object` - posthog_object */
    reference_type: ReferenceTypeEnumApi
    /** PostHog object kind used to resolve the reference.
     *
     * * `insight` - insight
     * * `hogql` - hogql
     * * `dashboard` - dashboard
     * * `error` - error
     * * `replay` - replay
     * * `flag` - flag
     * * `experiment` - experiment
     * * `survey` - survey
     * * `ticket` - ticket
     * * `report` - report
     * * `trace` - trace
     * * `eval` - eval
     * * `event` - event
     * * `cohort` - cohort
     * * `action` - action
     * * `person` - person */
    object_kind: ObjectKindEnumApi
    /**
     * Exact PostHog object identifier, flag key, event name, or SQL query.
     * @maxLength 16384
     */
    object_id: string
    /**
     * Completed assistant message identifiers that referenced the object.
     * @maxItems 100
     * @items.maxLength 255
     */
    source_message_ids: string[]
    /**
     * Number of distinct completed assistant messages that referenced the object.
     * @minimum 1
     */
    occurrence_count: number
}

export type TaskRunArtifactMetadataApi = TaskRunSkillBundleMetadataApi | TaskRunPostHogReferenceMetadataApi

/**
 * * `agent` - agent
 * * `user` - user
 */
export type UploadedByEnumApi = (typeof UploadedByEnumApi)[keyof typeof UploadedByEnumApi]

export const UploadedByEnumApi = {
    Agent: 'agent',
    User: 'user',
} as const

export interface TaskRunArtifactResponseApi {
    /** Stable identifier for the artifact within this run */
    id?: string
    /** Artifact file name */
    name: string
    /** Artifact classification (plan, context, etc.) */
    type: string
    /** Source of the artifact, such as agent_output or user_attachment */
    source?: string
    /** Artifact size in bytes */
    size?: number
    /** Optional MIME type */
    content_type?: string
    /** Structured metadata for a skill bundle or a PostHog object reference. */
    metadata?: TaskRunArtifactMetadataApi
    /** S3 object key for file artifacts. Reference artifacts do not have one. */
    storage_path?: string
    /** Timestamp when the artifact was uploaded or registered */
    uploaded_at: string
    /** Whether the artifact version was uploaded by the task agent or an interactive user.
     *
     * * `agent` - agent
     * * `user` - user */
    uploaded_by?: UploadedByEnumApi
    /** User id for an interactive user upload. Absent for agent uploads and legacy entries. */
    uploaded_by_user_id?: number
    /** Timestamp when a user dismissed the artifact. Absent while the artifact is shown. */
    dismissed_at?: string
    /** Stable download URL for the artifact. Populated on the finalize-upload response so the caller can link to the file; it redirects to a fresh presigned URL on each request and is not persisted on the manifest. */
    url?: string
}

/**
 * @nullable
 */
export type TaskRunDetailDTOApiOutput = { [key: string]: unknown } | null

export type TaskRunDetailDTOApiState = { [key: string]: unknown }

/**
 * Detail response for a task run.
 *
 * Reads from a frozen ``TaskRunDetailDTO`` produced by the facade mapper (which computes the
 * presigned ``log_url`` and parses ``runtime_adapter`` / ``provider`` / ``model`` /
 * ``reasoning_effort`` off the run state). ``task`` is the parent task id. Reused as the nested
 * ``latest_run`` shape by the task detail response.
 */
export interface TaskRunDetailDTOApi {
    id: string
    /** Parent task id this run belongs to. */
    task: string
    /** @nullable */
    stage: string | null
    /** @nullable */
    branch: string | null
    status: string
    environment: string
    /** Configured runtime adapter for this run, such as 'claude' or 'codex'.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /** Configured LLM provider for this run, such as 'anthropic' or 'openai'.
     *
     * * `anthropic` - anthropic
     * * `openai` - openai */
    provider?: TaskRunDetailDTOProviderEnumApi | null
    /**
     * Configured LLM model identifier for this run.
     * @nullable
     */
    model?: string | null
    /** Configured reasoning effort for this run when the selected model supports it.
     *
     * * `off` - off
     * * `minimal` - minimal
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: TaskRunReasoningEffortEnumApi | null
    /**
     * Presigned S3 URL for log access (valid for 1 hour).
     * @nullable
     */
    log_url?: string | null
    /** @nullable */
    error_message: string | null
    /** @nullable */
    output: TaskRunDetailDTOApiOutput
    /**
     * Latest summary for this task, including a summary inherited from an earlier run.
     * @nullable
     */
    task_summary: string | null
    /** Latest slug tags for this task, including tags inherited from an earlier run. */
    task_tags: string[]
    state: TaskRunDetailDTOApiState
    readonly artifacts: readonly TaskRunArtifactResponseApi[]
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    completed_at?: string | null
    /**
     * Earliest start time in UTC. Null for runs without a schedule.
     * @nullable
     */
    scheduled_at?: string | null
    /** True when this run's sandbox serves a dev stack preview, so clients can offer the preview link. Open it through the run's `preview/` endpoint, which mints a fresh access token on every request. */
    preview_available?: boolean
}

export interface SlackThreadReferenceDTOApi {
    url: string
    channel: string
    /** @nullable */
    created_at?: string | null
}

/**
 * * `posthog_desktop` - PostHog Desktop
 * * `posthog_mobile` - PostHog Mobile
 * * `posthog_web` - PostHog Web
 */
export type TaskClientProvenanceEnumApi = (typeof TaskClientProvenanceEnumApi)[keyof typeof TaskClientProvenanceEnumApi]

export const TaskClientProvenanceEnumApi = {
    PosthogDesktop: 'posthog_desktop',
    PosthogMobile: 'posthog_mobile',
    PosthogWeb: 'posthog_web',
} as const

/**
 * * `posthog_desktop` - PostHog Desktop
 * * `posthog_mobile` - PostHog Mobile
 * * `posthog_web` - PostHog Web
 * * `slack` - Slack
 */
export type TaskClientEnumApi = (typeof TaskClientEnumApi)[keyof typeof TaskClientEnumApi]

export const TaskClientEnumApi = {
    PosthogDesktop: 'posthog_desktop',
    PosthogMobile: 'posthog_mobile',
    PosthogWeb: 'posthog_web',
    Slack: 'slack',
} as const

/**
 * * `queued` - Queued
 * * `running` - Running
 * * `idle` - Idle
 * * `done` - Done
 */
export type TaskStatusEnumApi = (typeof TaskStatusEnumApi)[keyof typeof TaskStatusEnumApi]

export const TaskStatusEnumApi = {
    Queued: 'queued',
    Running: 'running',
    Idle: 'idle',
    Done: 'done',
} as const

/**
 * * `turn_closed` - Turn closed
 * * `user_stopped` - User stopped
 * * `provision_failed` - Provision failed
 * * `unexpected_failure` - Unexpected failure
 * * `timed_out` - Timed out
 * * `budget_spent` - Budget spent
 * * `credit_spent` - Credit spent
 * * `access_changed` - Access changed
 * * `finished` - Finished
 * * `closed` - Closed
 * * `cancelled` - Cancelled
 */
export type TaskStatusReasonEnumApi = (typeof TaskStatusReasonEnumApi)[keyof typeof TaskStatusReasonEnumApi]

export const TaskStatusReasonEnumApi = {
    TurnClosed: 'turn_closed',
    UserStopped: 'user_stopped',
    ProvisionFailed: 'provision_failed',
    UnexpectedFailure: 'unexpected_failure',
    TimedOut: 'timed_out',
    BudgetSpent: 'budget_spent',
    CreditSpent: 'credit_spent',
    AccessChanged: 'access_changed',
    Finished: 'finished',
    Closed: 'closed',
    Cancelled: 'cancelled',
} as const

/**
 * @nullable
 */
export type TaskDetailDTOApiJsonSchema = { [key: string]: unknown } | null

/**
 * Detail response for a task.
 *
 * Reads from a frozen ``TaskDetailDTO`` produced by the facade. ``github_integration`` /
 * ``github_user_integration`` are integration ids, ``signal_report`` is the report id, and
 * ``latest_run`` nests the run-detail shape. ``created_by`` mirrors core ``UserBasicSerializer``.
 */
export interface TaskDetailDTOApi {
    id: string
    /** @nullable */
    task_number: number | null
    slug: string
    title: string
    title_manually_set: boolean
    description: string
    origin_product: string
    /** Agent protocol and harness used for this task's runs.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime: TaskRuntimeEnumApi
    /** @nullable */
    repository: string | null
    repositories: string[]
    /** @nullable */
    github_integration: number | null
    /** @nullable */
    github_user_integration: string | null
    /** @nullable */
    signal_report: string | null
    /** @nullable */
    json_schema: TaskDetailDTOApiJsonSchema
    internal: boolean
    archived: boolean
    /** @nullable */
    archived_at: string | null
    /** Latest run details for this task */
    latest_run?: TaskRunDetailDTOApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    last_activity_at?: string | null
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    ci_prompt: string | null
    /** @nullable */
    channel?: string | null
    readonly slack_thread_references: readonly SlackThreadReferenceDTOApi[]
    /**
     * Stable key of the server-side flow that created this task, e.g. `desktop_onboarding_session:<user_id>`. Null for tasks people create themselves.
     * @nullable
     */
    origin_key?: string | null
    /** First-party PostHog client that created this task.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web */
    client_provenance?: TaskClientProvenanceEnumApi | null
    /** Client the latest person turn on this task came from. Null when no turn came from a known client.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web
     * * `slack` - Slack */
    last_client?: TaskClientEnumApi | null
    /**
     * When the latest person turn from `last_client` arrived.
     * @nullable
     */
    last_client_at?: string | null
    /**
     * GitLab integration for a task in a GitLab project. Null for GitHub tasks and tasks without a repository.
     * @nullable
     */
    repository_integration?: number | null
    /** Where the task is now. `queued` waits for a sandbox, `running` has a live run, `idle` can be woken by a follow-up and `done` is finished. Null on older tasks that have not been filled in yet.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done */
    status?: TaskStatusEnumApi | null
    /** Why the task stopped. Set only when `status` is `idle` or `done`.
     *
     * * `turn_closed` - Turn closed
     * * `user_stopped` - User stopped
     * * `provision_failed` - Provision failed
     * * `unexpected_failure` - Unexpected failure
     * * `timed_out` - Timed out
     * * `budget_spent` - Budget spent
     * * `credit_spent` - Credit spent
     * * `access_changed` - Access changed
     * * `finished` - Finished
     * * `closed` - Closed
     * * `cancelled` - Cancelled */
    status_reason?: TaskStatusReasonEnumApi | null
    /**
     * Message shown next to `status_reason`, such as the error from a failed run.
     * @nullable
     */
    status_detail?: string | null
}

/**
 * @nullable
 */
export type TaskBasicApiJsonSchema = { [key: string]: unknown } | null

/**
 * Basic list response for a task, returned when the list is asked for ``basic=true``.
 *
 * A surface that renders only a summary of each task asks for the basic payload and gets this
 * smaller shape. It drops the full ``description`` body, which dominates the list payload, and
 * replaces it with ``description_preview`` (the first characters) so a feed can still show a
 * prompt snippet. The default list response keeps the full ``description``, and ``retrieve``
 * always returns it. A client uses the ``search`` query parameter to match description text
 * server-side.
 */
export interface TaskBasicApi {
    id: string
    /** @nullable */
    task_number: number | null
    slug: string
    title: string
    title_manually_set: boolean
    origin_product: string
    /** Agent protocol and harness used for this task's runs.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime: TaskRuntimeEnumApi
    /** @nullable */
    repository: string | null
    repositories: string[]
    /** @nullable */
    github_integration: number | null
    /** @nullable */
    github_user_integration: string | null
    /** @nullable */
    signal_report: string | null
    /** @nullable */
    json_schema: TaskBasicApiJsonSchema
    internal: boolean
    archived: boolean
    /** @nullable */
    archived_at: string | null
    /** Latest run details for this task */
    latest_run?: TaskRunDetailDTOApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    last_activity_at?: string | null
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    ci_prompt: string | null
    /** @nullable */
    channel?: string | null
    readonly slack_thread_references: readonly SlackThreadReferenceDTOApi[]
    /**
     * Stable key of the server-side flow that created this task, e.g. `desktop_onboarding_session:<user_id>`. Null for tasks people create themselves.
     * @nullable
     */
    origin_key?: string | null
    /** First-party PostHog client that created this task.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web */
    client_provenance?: TaskClientProvenanceEnumApi | null
    /** Client the latest person turn on this task came from. Null when no turn came from a known client.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web
     * * `slack` - Slack */
    last_client?: TaskClientEnumApi | null
    /**
     * When the latest person turn from `last_client` arrived.
     * @nullable
     */
    last_client_at?: string | null
    /**
     * GitLab integration for a task in a GitLab project. Null for GitHub tasks and tasks without a repository.
     * @nullable
     */
    repository_integration?: number | null
    /** Where the task is now. `queued` waits for a sandbox, `running` has a live run, `idle` can be woken by a follow-up and `done` is finished. Null on older tasks that have not been filled in yet.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done */
    status?: TaskStatusEnumApi | null
    /** Why the task stopped. Set only when `status` is `idle` or `done`.
     *
     * * `turn_closed` - Turn closed
     * * `user_stopped` - User stopped
     * * `provision_failed` - Provision failed
     * * `unexpected_failure` - Unexpected failure
     * * `timed_out` - Timed out
     * * `budget_spent` - Budget spent
     * * `credit_spent` - Credit spent
     * * `access_changed` - Access changed
     * * `finished` - Finished
     * * `closed` - Closed
     * * `cancelled` - Cancelled */
    status_reason?: TaskStatusReasonEnumApi | null
    /**
     * Message shown next to `status_reason`, such as the error from a failed run.
     * @nullable
     */
    status_detail?: string | null
    /** First 1000 characters of the description, so a summary surface can show a prompt snippet without the full body. Open the task for the complete text. */
    readonly description_preview: string
}

export type TaskListItemApi = TaskDetailDTOApi | TaskBasicApi

export interface PaginatedTaskListItemListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TaskListItemApi[]
}

/**
 * * `onboarding` - Onboarding
 * * `account_audit` - Account audit
 * * `error_tracking` - Error Tracking
 * * `eval_clusters` - Eval Clusters
 * * `user_created` - User Created
 * * `slack` - Slack
 * * `support_queue` - Support Queue
 * * `session_summaries` - Session Summaries
 * * `posthog_ai` - PostHog AI
 * * `experiments` - Experiments
 * * `signal_report` - Signal Report
 * * `autoresearch` - Autoresearch
 * * `signals_scout` - Signals Scout
 * * `scout_suggestions` - Signals Scout Suggestions
 * * `support_reply` - Support Reply
 * * `hogdesk` - HogDesk
 * * `review_hog` - ReviewHog
 * * `image_builder` - Image Builder
 * * `loop` - Loop
 * * `mcp_analytics` - MCP Analytics
 * * `signals_chat` - Signals Chat
 * * `task_analysis` - Task Analysis
 * * `workflow` - Workflow
 * * `space_setup` - Space Setup
 * * `business_knowledge` - Business Knowledge
 * * `metrics_import` - Metrics Import
 * * `knowledge_writer` - Knowledge Writer
 * * `context_layer` - Context Layer
 * * `feature_flags` - Feature Flags
 */
export type TaskOriginProductEnumApi = (typeof TaskOriginProductEnumApi)[keyof typeof TaskOriginProductEnumApi]

export const TaskOriginProductEnumApi = {
    Onboarding: 'onboarding',
    AccountAudit: 'account_audit',
    ErrorTracking: 'error_tracking',
    EvalClusters: 'eval_clusters',
    UserCreated: 'user_created',
    Slack: 'slack',
    SupportQueue: 'support_queue',
    SessionSummaries: 'session_summaries',
    PosthogAi: 'posthog_ai',
    Experiments: 'experiments',
    SignalReport: 'signal_report',
    Autoresearch: 'autoresearch',
    SignalsScout: 'signals_scout',
    ScoutSuggestions: 'scout_suggestions',
    SupportReply: 'support_reply',
    Hogdesk: 'hogdesk',
    ReviewHog: 'review_hog',
    ImageBuilder: 'image_builder',
    Loop: 'loop',
    McpAnalytics: 'mcp_analytics',
    SignalsChat: 'signals_chat',
    TaskAnalysis: 'task_analysis',
    Workflow: 'workflow',
    SpaceSetup: 'space_setup',
    BusinessKnowledge: 'business_knowledge',
    MetricsImport: 'metrics_import',
    KnowledgeWriter: 'knowledge_writer',
    ContextLayer: 'context_layer',
    FeatureFlags: 'feature_flags',
} as const

/**
 * * `low` - low
 * * `medium` - medium
 * * `high` - high
 * * `xhigh` - xhigh
 * * `max` - max
 * * `ultracode` - ultracode
 */
export type ReasoningEffortEnumApi = (typeof ReasoningEffortEnumApi)[keyof typeof ReasoningEffortEnumApi]

export const ReasoningEffortEnumApi = {
    Low: 'low',
    Medium: 'medium',
    High: 'high',
    Xhigh: 'xhigh',
    Max: 'max',
    Ultracode: 'ultracode',
} as const

/**
 * * `default` - default
 * * `acceptEdits` - acceptEdits
 * * `plan` - plan
 * * `bypassPermissions` - bypassPermissions
 * * `auto` - auto
 * * `read-only` - read-only
 * * `full-access` - full-access
 */
export type TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi =
    (typeof TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi)[keyof typeof TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi]

export const TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi = {
    Default: 'default',
    AcceptEdits: 'acceptEdits',
    Plan: 'plan',
    BypassPermissions: 'bypassPermissions',
    Auto: 'auto',
    ReadOnly: 'read-only',
    FullAccess: 'full-access',
} as const

export interface TaskRunOptionsRepositoryApi {
    /**
     * GitHub repository in `organization/repo` format.
     * @maxLength 255
     */
    name: string
    /**
     * Branch the first run starts from. Omit to use the repository's default branch.
     * @maxLength 255
     * @nullable
     */
    initial_branch?: string | null
}

/**
 * JSON schema that the agent's final answer must match.
 */
export type TaskRunOptionsRequestApiOutputSchema = { [key: string]: unknown }

export interface TaskRunOptionsRequestApi {
    /** Agent protocol and harness for the task. It must be one the profile allows.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime?: TaskRuntimeEnumApi
    /** Agent harness for the first run. Derived from the model when omitted.
     *
     * * `claude` - claude
     * * `codex` - codex */
    adapter?: RuntimeAdapterEnumApi
    /** LLM model for the first run. */
    model?: string
    /** Reasoning effort for the first run, for models that support it.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi
    /**
     * GitHub repositories available to the task. The first one's initial branch starts the first run.
     * @maxItems 10
     */
    repositories?: TaskRunOptionsRepositoryApi[]
    /** JSON schema that the agent's final answer must match. */
    output_schema?: TaskRunOptionsRequestApiOutputSchema
    /** The agent's starting permission mode for the first run.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi
    /** When true, the agent pushes its work and opens a draft pull request when it finishes. */
    auto_publish?: boolean
}

/**
 * * `signal_report` - Signal Report
 * * `hog_flow` - Hog Flow
 */
export type PublicTaskSourceKindEnumApi = (typeof PublicTaskSourceKindEnumApi)[keyof typeof PublicTaskSourceKindEnumApi]

export const PublicTaskSourceKindEnumApi = {
    SignalReport: 'signal_report',
    HogFlow: 'hog_flow',
} as const

export interface TaskSourceRequestApi {
    /** The kind of row the task starts from. It must be the kind the profile takes.
     *
     * * `signal_report` - Signal Report
     * * `hog_flow` - Hog Flow */
    kind: PublicTaskSourceKindEnumApi
    /**
     * ID of that row. It must belong to the current project.
     * @maxLength 64
     */
    id: string
}

export interface TaskCreateApi {
    /**
     * Short human-readable title. Auto-generated from `description` when omitted.
     * @maxLength 255
     */
    title?: string
    /** Whether the title was set by a human (vs auto-generated from the description). */
    title_manually_set?: boolean
    /** Free-form description of the work to be done. Used as the prompt passed to the agent. */
    description?: string
    /** PostHog product or surface that created this task (e.g. error_tracking, slack, user_created). Origins reserved for server-created agents cannot be set through this API.
     *
     * * `onboarding` - Onboarding
     * * `account_audit` - Account audit
     * * `error_tracking` - Error Tracking
     * * `eval_clusters` - Eval Clusters
     * * `user_created` - User Created
     * * `slack` - Slack
     * * `support_queue` - Support Queue
     * * `session_summaries` - Session Summaries
     * * `posthog_ai` - PostHog AI
     * * `experiments` - Experiments
     * * `signal_report` - Signal Report
     * * `autoresearch` - Autoresearch
     * * `signals_scout` - Signals Scout
     * * `scout_suggestions` - Signals Scout Suggestions
     * * `support_reply` - Support Reply
     * * `hogdesk` - HogDesk
     * * `review_hog` - ReviewHog
     * * `image_builder` - Image Builder
     * * `loop` - Loop
     * * `mcp_analytics` - MCP Analytics
     * * `signals_chat` - Signals Chat
     * * `task_analysis` - Task Analysis
     * * `workflow` - Workflow
     * * `space_setup` - Space Setup
     * * `business_knowledge` - Business Knowledge
     * * `metrics_import` - Metrics Import
     * * `knowledge_writer` - Knowledge Writer
     * * `context_layer` - Context Layer
     * * `feature_flags` - Feature Flags */
    origin_product?: TaskOriginProductEnumApi
    /**
     * Target repository. For GitHub, use `organization/repo` (e.g. `posthog/posthog-js`). For GitLab, set `repository_integration` and use the full project path, which can include nested groups (e.g. `acme/platform/api`).
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
    /**
     * GitHub repositories available to this task, each in `organization/repo` format.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * GitHub integration for this task.
     * @nullable
     */
    github_integration?: number | null
    /**
     * GitLab integration for a task in a GitLab project on gitlab.com. Requires `repository`. Leave `github_integration` and `github_user_integration` empty.
     * @nullable
     */
    repository_integration?: number | null
    /**
     * User-scoped GitHub integration to use for user-authored cloud runs.
     * @nullable
     */
    github_user_integration?: string | null
    /**
     * Signal report this task implements, when created from a report.
     * @nullable
     */
    signal_report?: string | null
    /**
     * How the created task relates to the signal report (e.g. 'implementation', 'discussion'). Recorded as a signals task_run work-log entry; 'implementation' also opens the auto-start spend gate. Any routing-safe identifier (lowercase letters, numbers, '_', '-') is accepted except labels reserved for server-created tasks ('research', 'repo_selection', 'scout'). Non-implementation labels count toward the report's discussion task limit.
     * @maxLength 200
     */
    signal_report_task_relationship?: string
    /** JSON schema used to validate the output of the task. */
    json_schema?: unknown
    /** If true, the task is hidden from default list responses. */
    archived?: boolean
    /**
     * Custom prompt for CI fixes. If blank, a default prompt will be used.
     * @nullable
     */
    ci_prompt?: string | null
    /**
     * Base branch for the first run when start_run is true, or for matching a pre-warmed run. Omit to use the repository's default branch. Write-only and not persisted on the task.
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** Runtime adapter ('claude' or 'codex') for the first run when start_run is true, or for matching a pre-warmed run. A different adapter prevents warm reuse. Write-only and not persisted on the task.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /**
     * LLM model for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     * @nullable
     */
    model?: string | null
    /** Reasoning effort for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi | null
    /** Agent permission mode for the first run when start_run is true, or for matching a pre-warmed run. Omit to match any warm permission mode. Write-only.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi | null
    /**
     * First user message when start_run is true or creation reuses a pre-warmed run. This message can differ from description. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    pending_user_message?: string | null
    /**
     * Run artifact ids (already uploaded to the pre-warmed Run) to attach to the forwarded first message when creation reuses that warm Run, e.g. skill bundles or file attachments. If any id is missing from the warm Run's manifest, warm reuse is skipped and the task is created cold. Ignored when no warm Run is matched. Not supported when start_run is true.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
    /**
     * When true, the agent pushes its work and opens a draft pull request on completion without an explicit request. Applies when start_run is true or creation reuses a pre-warmed run. Resumed runs keep this setting. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    auto_publish?: boolean | null
    /**
     * Channel this task is owned by (the channel it was kicked off in).
     * @nullable
     */
    channel?: string | null
    /**
     * Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.
     * @nullable
     */
    scheduled_at?: string | null
    /**
     * Identity of this submission when targeting a warm run. Keep it unchanged on retries; a different submission may fall back to a cold task if the warm run was already claimed.
     * @nullable
     */
    warm_submission_id?: string | null
    /**
     * Target an unused warm run owned by this user. All sandbox settings must match except permission mode, which is acknowledged before the first message.
     * @nullable
     */
    warm_run_id?: string | null
    /** Create the first cloud run. It starts immediately unless scheduled_at is set. */
    start_run?: boolean
    /**
     * Question to forward to the signal report's scout when creating a discussion task. Send an empty string when there is no question. Omit only for older clients that embed the question in the task description. Not persisted on the task.
     * @maxLength 4000
     */
    signal_report_discussion_question?: string
    /** Text the server generates the title from instead of `description`. Lets a client whose `description` is only an attachment summary (e.g. pasted text stored as a file) supply the real content for naming, so `description` (the prompt passed to the agent) stays unchanged. Not persisted. */
    naming_source?: string
    /**
     * Sandbox environment for the first run when start_run is true, or for matching a pre-warmed run. Not persisted on the task.
     * @nullable
     */
    sandbox_environment_id?: string | null
    /**
     * Custom image for the first run when start_run is true, or for matching a pre-warmed run. Not persisted on the task.
     * @nullable
     */
    custom_image_id?: string | null
    /** Agent protocol and harness used for this task's runs. Defaults to ACP when omitted.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime?: TaskRuntimeEnumApi
    /**
     * Key of a public task profile, which sets the limits for this kind of task. Omit it to create a task from `origin_product` as before.
     * @maxLength 64
     */
    profile?: string
    /** Settings for this task, checked against the profile. Only the options the profile makes public are accepted. Requires `profile`. Do not repeat a setting that you also send at the top level. Settings for the first run also require `start_run`: `adapter`, `model`, `reasoning_effort`, `permission_mode`, `auto_publish` and the `initial_branch` of a repository. */
    options?: TaskRunOptionsRequestApi
    /** The row this task starts from, for profiles that take one. Requires `profile`. */
    source?: TaskSourceRequestApi
    /**
     * Makes the request safe to retry. Sending the same key with the same body returns the task that the first request created. The same key with a different body is refused. Requires `profile`.
     * @maxLength 64
     */
    idempotency_key?: string
}

/**
 * @nullable
 */
export type TaskCreateResponseDTOApiJsonSchema = { [key: string]: unknown } | null

/**
 * Detail response for a task.
 *
 * Reads from a frozen ``TaskDetailDTO`` produced by the facade. ``github_integration`` /
 * ``github_user_integration`` are integration ids, ``signal_report`` is the report id, and
 * ``latest_run`` nests the run-detail shape. ``created_by`` mirrors core ``UserBasicSerializer``.
 */
export interface TaskCreateResponseDTOApi {
    id: string
    /** @nullable */
    task_number: number | null
    slug: string
    title: string
    title_manually_set: boolean
    description: string
    origin_product: string
    /** Agent protocol and harness used for this task's runs.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime: TaskRuntimeEnumApi
    /** @nullable */
    repository: string | null
    repositories: string[]
    /** @nullable */
    github_integration: number | null
    /** @nullable */
    github_user_integration: string | null
    /** @nullable */
    signal_report: string | null
    /** @nullable */
    json_schema: TaskCreateResponseDTOApiJsonSchema
    internal: boolean
    archived: boolean
    /** @nullable */
    archived_at: string | null
    /** Latest run details for this task */
    latest_run?: TaskRunDetailDTOApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    last_activity_at?: string | null
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    ci_prompt: string | null
    /** @nullable */
    channel?: string | null
    readonly slack_thread_references: readonly SlackThreadReferenceDTOApi[]
    /**
     * Stable key of the server-side flow that created this task, e.g. `desktop_onboarding_session:<user_id>`. Null for tasks people create themselves.
     * @nullable
     */
    origin_key?: string | null
    /** First-party PostHog client that created this task.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web */
    client_provenance?: TaskClientProvenanceEnumApi | null
    /** Client the latest person turn on this task came from. Null when no turn came from a known client.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web
     * * `slack` - Slack */
    last_client?: TaskClientEnumApi | null
    /**
     * When the latest person turn from `last_client` arrived.
     * @nullable
     */
    last_client_at?: string | null
    /**
     * GitLab integration for a task in a GitLab project. Null for GitHub tasks and tasks without a repository.
     * @nullable
     */
    repository_integration?: number | null
    /** Where the task is now. `queued` waits for a sandbox, `running` has a live run, `idle` can be woken by a follow-up and `done` is finished. Null on older tasks that have not been filled in yet.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done */
    status?: TaskStatusEnumApi | null
    /** Why the task stopped. Set only when `status` is `idle` or `done`.
     *
     * * `turn_closed` - Turn closed
     * * `user_stopped` - User stopped
     * * `provision_failed` - Provision failed
     * * `unexpected_failure` - Unexpected failure
     * * `timed_out` - Timed out
     * * `budget_spent` - Budget spent
     * * `credit_spent` - Credit spent
     * * `access_changed` - Access changed
     * * `finished` - Finished
     * * `closed` - Closed
     * * `cancelled` - Cancelled */
    status_reason?: TaskStatusReasonEnumApi | null
    /**
     * Message shown next to `status_reason`, such as the error from a failed run.
     * @nullable
     */
    status_detail?: string | null
    /** Error returned when the task was created but its first run could not start. */
    run_error?: string
}

export interface TaskWriteApi {
    /**
     * Short human-readable title. Auto-generated from `description` when omitted.
     * @maxLength 255
     */
    title?: string
    /** Whether the title was set by a human (vs auto-generated from the description). */
    title_manually_set?: boolean
    /** Free-form description of the work to be done. Used as the prompt passed to the agent. */
    description?: string
    /** PostHog product or surface that created this task (e.g. error_tracking, slack, user_created). Origins reserved for server-created agents cannot be set through this API.
     *
     * * `onboarding` - Onboarding
     * * `account_audit` - Account audit
     * * `error_tracking` - Error Tracking
     * * `eval_clusters` - Eval Clusters
     * * `user_created` - User Created
     * * `slack` - Slack
     * * `support_queue` - Support Queue
     * * `session_summaries` - Session Summaries
     * * `posthog_ai` - PostHog AI
     * * `experiments` - Experiments
     * * `signal_report` - Signal Report
     * * `autoresearch` - Autoresearch
     * * `signals_scout` - Signals Scout
     * * `scout_suggestions` - Signals Scout Suggestions
     * * `support_reply` - Support Reply
     * * `hogdesk` - HogDesk
     * * `review_hog` - ReviewHog
     * * `image_builder` - Image Builder
     * * `loop` - Loop
     * * `mcp_analytics` - MCP Analytics
     * * `signals_chat` - Signals Chat
     * * `task_analysis` - Task Analysis
     * * `workflow` - Workflow
     * * `space_setup` - Space Setup
     * * `business_knowledge` - Business Knowledge
     * * `metrics_import` - Metrics Import
     * * `knowledge_writer` - Knowledge Writer
     * * `context_layer` - Context Layer
     * * `feature_flags` - Feature Flags */
    origin_product?: TaskOriginProductEnumApi
    /**
     * Target repository. For GitHub, use `organization/repo` (e.g. `posthog/posthog-js`). For GitLab, set `repository_integration` and use the full project path, which can include nested groups (e.g. `acme/platform/api`).
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
    /**
     * GitHub repositories available to this task, each in `organization/repo` format.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * GitHub integration for this task.
     * @nullable
     */
    github_integration?: number | null
    /**
     * GitLab integration for a task in a GitLab project on gitlab.com. Requires `repository`. Leave `github_integration` and `github_user_integration` empty.
     * @nullable
     */
    repository_integration?: number | null
    /**
     * User-scoped GitHub integration to use for user-authored cloud runs.
     * @nullable
     */
    github_user_integration?: string | null
    /**
     * Signal report this task implements, when created from a report.
     * @nullable
     */
    signal_report?: string | null
    /**
     * How the created task relates to the signal report (e.g. 'implementation', 'discussion'). Recorded as a signals task_run work-log entry; 'implementation' also opens the auto-start spend gate. Any routing-safe identifier (lowercase letters, numbers, '_', '-') is accepted except labels reserved for server-created tasks ('research', 'repo_selection', 'scout'). Non-implementation labels count toward the report's discussion task limit.
     * @maxLength 200
     */
    signal_report_task_relationship?: string
    /** JSON schema used to validate the output of the task. */
    json_schema?: unknown
    /** If true, the task is hidden from default list responses. */
    archived?: boolean
    /**
     * Custom prompt for CI fixes. If blank, a default prompt will be used.
     * @nullable
     */
    ci_prompt?: string | null
    /**
     * Base branch for the first run when start_run is true, or for matching a pre-warmed run. Omit to use the repository's default branch. Write-only and not persisted on the task.
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** Runtime adapter ('claude' or 'codex') for the first run when start_run is true, or for matching a pre-warmed run. A different adapter prevents warm reuse. Write-only and not persisted on the task.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /**
     * LLM model for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     * @nullable
     */
    model?: string | null
    /** Reasoning effort for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi | null
    /** Agent permission mode for the first run when start_run is true, or for matching a pre-warmed run. Omit to match any warm permission mode. Write-only.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi | null
    /**
     * First user message when start_run is true or creation reuses a pre-warmed run. This message can differ from description. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    pending_user_message?: string | null
    /**
     * Run artifact ids (already uploaded to the pre-warmed Run) to attach to the forwarded first message when creation reuses that warm Run, e.g. skill bundles or file attachments. If any id is missing from the warm Run's manifest, warm reuse is skipped and the task is created cold. Ignored when no warm Run is matched. Not supported when start_run is true.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
    /**
     * When true, the agent pushes its work and opens a draft pull request on completion without an explicit request. Applies when start_run is true or creation reuses a pre-warmed run. Resumed runs keep this setting. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    auto_publish?: boolean | null
    /**
     * Channel this task is owned by (the channel it was kicked off in).
     * @nullable
     */
    channel?: string | null
}

export interface PatchedTaskWriteApi {
    /**
     * Short human-readable title. Auto-generated from `description` when omitted.
     * @maxLength 255
     */
    title?: string
    /** Whether the title was set by a human (vs auto-generated from the description). */
    title_manually_set?: boolean
    /** Free-form description of the work to be done. Used as the prompt passed to the agent. */
    description?: string
    /** PostHog product or surface that created this task (e.g. error_tracking, slack, user_created). Origins reserved for server-created agents cannot be set through this API.
     *
     * * `onboarding` - Onboarding
     * * `account_audit` - Account audit
     * * `error_tracking` - Error Tracking
     * * `eval_clusters` - Eval Clusters
     * * `user_created` - User Created
     * * `slack` - Slack
     * * `support_queue` - Support Queue
     * * `session_summaries` - Session Summaries
     * * `posthog_ai` - PostHog AI
     * * `experiments` - Experiments
     * * `signal_report` - Signal Report
     * * `autoresearch` - Autoresearch
     * * `signals_scout` - Signals Scout
     * * `scout_suggestions` - Signals Scout Suggestions
     * * `support_reply` - Support Reply
     * * `hogdesk` - HogDesk
     * * `review_hog` - ReviewHog
     * * `image_builder` - Image Builder
     * * `loop` - Loop
     * * `mcp_analytics` - MCP Analytics
     * * `signals_chat` - Signals Chat
     * * `task_analysis` - Task Analysis
     * * `workflow` - Workflow
     * * `space_setup` - Space Setup
     * * `business_knowledge` - Business Knowledge
     * * `metrics_import` - Metrics Import
     * * `knowledge_writer` - Knowledge Writer
     * * `context_layer` - Context Layer
     * * `feature_flags` - Feature Flags */
    origin_product?: TaskOriginProductEnumApi
    /**
     * Target repository. For GitHub, use `organization/repo` (e.g. `posthog/posthog-js`). For GitLab, set `repository_integration` and use the full project path, which can include nested groups (e.g. `acme/platform/api`).
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
    /**
     * GitHub repositories available to this task, each in `organization/repo` format.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * GitHub integration for this task.
     * @nullable
     */
    github_integration?: number | null
    /**
     * GitLab integration for a task in a GitLab project on gitlab.com. Requires `repository`. Leave `github_integration` and `github_user_integration` empty.
     * @nullable
     */
    repository_integration?: number | null
    /**
     * User-scoped GitHub integration to use for user-authored cloud runs.
     * @nullable
     */
    github_user_integration?: string | null
    /**
     * Signal report this task implements, when created from a report.
     * @nullable
     */
    signal_report?: string | null
    /**
     * How the created task relates to the signal report (e.g. 'implementation', 'discussion'). Recorded as a signals task_run work-log entry; 'implementation' also opens the auto-start spend gate. Any routing-safe identifier (lowercase letters, numbers, '_', '-') is accepted except labels reserved for server-created tasks ('research', 'repo_selection', 'scout'). Non-implementation labels count toward the report's discussion task limit.
     * @maxLength 200
     */
    signal_report_task_relationship?: string
    /** JSON schema used to validate the output of the task. */
    json_schema?: unknown
    /** If true, the task is hidden from default list responses. */
    archived?: boolean
    /**
     * Custom prompt for CI fixes. If blank, a default prompt will be used.
     * @nullable
     */
    ci_prompt?: string | null
    /**
     * Base branch for the first run when start_run is true, or for matching a pre-warmed run. Omit to use the repository's default branch. Write-only and not persisted on the task.
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** Runtime adapter ('claude' or 'codex') for the first run when start_run is true, or for matching a pre-warmed run. A different adapter prevents warm reuse. Write-only and not persisted on the task.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /**
     * LLM model for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     * @nullable
     */
    model?: string | null
    /** Reasoning effort for the first run when start_run is true, or for matching a pre-warmed run. Write-only.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi | null
    /** Agent permission mode for the first run when start_run is true, or for matching a pre-warmed run. Omit to match any warm permission mode. Write-only.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi | null
    /**
     * First user message when start_run is true or creation reuses a pre-warmed run. This message can differ from description. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    pending_user_message?: string | null
    /**
     * Run artifact ids (already uploaded to the pre-warmed Run) to attach to the forwarded first message when creation reuses that warm Run, e.g. skill bundles or file attachments. If any id is missing from the warm Run's manifest, warm reuse is skipped and the task is created cold. Ignored when no warm Run is matched. Not supported when start_run is true.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
    /**
     * When true, the agent pushes its work and opens a draft pull request on completion without an explicit request. Applies when start_run is true or creation reuses a pre-warmed run. Resumed runs keep this setting. Ignored if creation does not start a run. Write-only and not persisted on the task.
     * @nullable
     */
    auto_publish?: boolean | null
    /**
     * Channel this task is owned by (the channel it was kicked off in).
     * @nullable
     */
    channel?: string | null
}

export interface TaskArtifactApi {
    /** Stable artifact id used to filter task comments. */
    id: string
    /** Artifact type: artifact or canvas. */
    type: string
    /** Display name of the artifact. */
    name: string
}

export interface TaskArtifactsResponseApi {
    /** Artifacts and canvases linked to this task. */
    artifacts: TaskArtifactApi[]
}

export interface TaskCommentTargetApi {
    /** Stable target id. */
    id: string
    /** Target type: task, artifact, canvas, preview, or browser. */
    type: string
    /** Display name of the comment target. */
    name: string
}

export interface TaskCommentSummaryApi {
    /** Root comment id. */
    id: string
    /** Task, artifact, canvas, preview, or in-app browser page receiving the comment. */
    target: TaskCommentTargetApi
    /** Bounded excerpt of the root comment body. */
    content: string
    /** Whether the root comment body has more content. */
    content_truncated: boolean
    /**
     * Text selected when the comment was created.
     * @nullable
     */
    selected_text: string | null
    /** When the root comment was created. */
    created_at: string
    /** Number of human replies. */
    reply_count: number
    /** Whether the comment is resolved. */
    resolved: boolean
}

export interface TaskCommentsResponseApi {
    /** Root comments, newest first. */
    comments: TaskCommentSummaryApi[]
    /**
     * Opaque cursor for the next page, or null.
     * @nullable
     */
    next: string | null
}

export interface TaskCommentAnchorApi {
    /** Anchor kind. */
    kind?: string
    /** Selected text. */
    quote?: string
    /** Text immediately before the selection. */
    prefix?: string
    /** Text immediately after the selection. */
    suffix?: string
    /**
     * Selection start offset.
     * @minimum 0
     */
    start?: number
    /**
     * Selection end offset.
     * @minimum 1
     */
    end?: number
    /**
     * Horizontal region position.
     * @minimum 0
     * @maximum 1
     */
    x?: number
    /**
     * Vertical region position.
     * @minimum 0
     * @maximum 1
     */
    y?: number
    /**
     * Region width.
     * @minimum 0
     * @maximum 1
     */
    width?: number
    /**
     * Region height.
     * @minimum 0
     * @maximum 1
     */
    height?: number
}

export interface TaskCommentEntryApi {
    /** Comment id. */
    id: string
    /** Byte-bounded comment body chunk. */
    content: string
    /** Whether this comment body has more content. */
    content_truncated: boolean
    /** Byte offset where this body chunk starts. */
    content_offset: number
    /**
     * Byte offset for the next body chunk, or null when complete.
     * @nullable
     */
    content_next_offset: number | null
    /**
     * Comment author's display name.
     * @nullable
     */
    author: string | null
    /** When the comment was created. */
    created_at: string
    /** Normalized text or document anchor. */
    anchor: TaskCommentAnchorApi | null
    /**
     * Canvas version receiving the comment.
     * @nullable
     */
    canvas_version_id: string | null
}

export interface TaskCommentDetailApi {
    /** Root comment id. */
    id: string
    /** Task, artifact, canvas, preview, or in-app browser page receiving the comment. */
    target: TaskCommentTargetApi
    /** Whether the comment is resolved. */
    resolved: boolean
    /** Comments in this page, oldest first. */
    comments: TaskCommentEntryApi[]
    /**
     * Opaque cursor for the next page, or null.
     * @nullable
     */
    next: string | null
}

/**
 * Request body for handing a task off to a colleague: they become its owner.
 */
export interface TaskHandoffRequestApi {
    /**
     * ID of the user taking over the task. Must have access to this project and not be the task's current owner.
     * @minimum 1
     */
    user: number
}

export interface TaskPinRequestApi {
    /** Whether the task should be pinned for the requester. */
    pinned: boolean
}

export interface TaskPinResponseApi {
    /** Task whose pin state was updated. */
    task_id: string
    /** Current pin state for the requester. */
    pinned: boolean
}

/**
 * Request body for the presence beacon and beacon-leave endpoints.
 *
 * `device_id` is the UUID of the caller's `UserPushToken` row, which the
 * client received when it registered for push via `/api/users/@me/push_tokens/`.
 * The client is expected to use the same identifier on the beacon and leave
 * calls; if the user has unregistered the underlying push token, the value
 * won't resolve and the call returns 404 — at which point pushes were
 * already not going there anyway.
 */
export interface TaskPresenceBeaconRequestApi {
    /** UUID of the caller's UserPushToken (returned by `/api/users/@me/push_tokens/` on register). */
    device_id: string
}

export interface TaskReviewFileApi {
    /** Repository-relative path. */
    filename: string
    /** Change type reported by GitHub. */
    status: string
    /** Added lines. */
    additions: number
    /** Removed lines. */
    deletions: number
    /** Unified diff, limited to 20,000 characters per file. */
    patch: string
    /** Open GitHub to read the complete or binary change. */
    truncated: boolean
}

export interface TaskReviewApi {
    /** GitHub pull request URL. */
    url: string
    /** Pull request title. */
    title: string
    /** Pull request state. */
    state: string
    /** Combined check result. */
    ci_status: string
    /** Head commit used for the check result. */
    head_sha: string
    /** Changed files on this page. */
    files: TaskReviewFileApi[]
    /** Whether another file page is available. */
    has_more: boolean
}

/**
 * * `http` - http
 * * `sse` - sse
 */
export type ImportedMcpServerTypeEnumApi =
    (typeof ImportedMcpServerTypeEnumApi)[keyof typeof ImportedMcpServerTypeEnumApi]

export const ImportedMcpServerTypeEnumApi = {
    Http: 'http',
    Sse: 'sse',
} as const

export interface ImportedMcpServerHeaderApi {
    /** @maxLength 256 */
    name: string
    /** @maxLength 4096 */
    value: string
}

/**
 * One client-imported MCP server, in the agent server's --mcpServers entry shape.
 */
export interface ImportedMcpServerApi {
    type: ImportedMcpServerTypeEnumApi
    /** @maxLength 64 */
    name: string
    /** @maxLength 2048 */
    url: string
    headers?: ImportedMcpServerHeaderApi[]
}

/**
 * One desktop-only MCP server relayed into the run — a name only, never configuration.
 */
export interface RelayedMcpServerApi {
    /** @maxLength 64 */
    name: string
}

/**
 * * `posthog-gateway` - posthog-gateway
 * * `own-subscription` - own-subscription
 */
export type ModelAccessEnumApi = (typeof ModelAccessEnumApi)[keyof typeof ModelAccessEnumApi]

export const ModelAccessEnumApi = {
    PosthogGateway: 'posthog-gateway',
    OwnSubscription: 'own-subscription',
} as const

/**
 * * `interactive` - interactive
 * * `background` - background
 */
export type TaskExecutionModeEnumApi = (typeof TaskExecutionModeEnumApi)[keyof typeof TaskExecutionModeEnumApi]

export const TaskExecutionModeEnumApi = {
    Interactive: 'interactive',
    Background: 'background',
} as const

/**
 * * `user` - user
 * * `bot` - bot
 */
export type PrAuthorshipModeEnumApi = (typeof PrAuthorshipModeEnumApi)[keyof typeof PrAuthorshipModeEnumApi]

export const PrAuthorshipModeEnumApi = {
    User: 'user',
    Bot: 'bot',
} as const

/**
 * * `manual` - manual
 * * `signal_report` - signal_report
 * * `agent` - agent
 */
export type RunSourceEnumApi = (typeof RunSourceEnumApi)[keyof typeof RunSourceEnumApi]

export const RunSourceEnumApi = {
    Manual: 'manual',
    SignalReport: 'signal_report',
    Agent: 'agent',
} as const

/**
 * * `claude` - claude
 */
export type ClaudeRuntimeAdapterEnumApi = (typeof ClaudeRuntimeAdapterEnumApi)[keyof typeof ClaudeRuntimeAdapterEnumApi]

export const ClaudeRuntimeAdapterEnumApi = {
    Claude: 'claude',
} as const

/**
 * * `200k` - 200k
 * * `1m` - 1m
 */
export type ContextWindowEnumApi = (typeof ContextWindowEnumApi)[keyof typeof ContextWindowEnumApi]

export const ContextWindowEnumApi = {
    '200k': '200k',
    '1m': '1m',
} as const

/**
 * * `default` - default
 * * `acceptEdits` - acceptEdits
 * * `plan` - plan
 * * `bypassPermissions` - bypassPermissions
 * * `auto` - auto
 */
export type InitialPermissionModeEnumApi =
    (typeof InitialPermissionModeEnumApi)[keyof typeof InitialPermissionModeEnumApi]

export const InitialPermissionModeEnumApi = {
    Default: 'default',
    AcceptEdits: 'acceptEdits',
    Plan: 'plan',
    BypassPermissions: 'bypassPermissions',
    Auto: 'auto',
} as const

/**
 * Request body for creating a new task run
 */
export interface ClaudeTaskRunCreateSchemaApi {
    /**
     * Local url-based MCP servers from the creating client (PostHog Desktop) to make available inside the cloud sandbox. Header values are treated as credentials: stored encrypted and never returned by the API.
     * @nullable
     */
    imported_mcp_servers?: ImportedMcpServerApi[] | null
    /**
     * Names of desktop-only MCP servers the creating client (PostHog Desktop) relays into the cloud sandbox over the durable event/command channel. Names only — the server configuration (command, env, URL, headers) never crosses the wire.
     * @nullable
     */
    relayed_mcp_servers?: RelayedMcpServerApi[] | null
    /**
     * Whether rtk command-output compression is enabled for this run. Omitted or null follows the server-side default (enabled); false opts this run out.
     * @nullable
     */
    rtk_enabled?: boolean | null
    /**
     * Whether the Benjamin-Plus token-efficiency instruction applies to this run. Omitted or null lets the server decide from the feature flag; true or false pins the choice for this run.
     * @nullable
     */
    benjamin_enabled?: boolean | null
    /** How the Claude runtime pays for model use. 'own-subscription' makes the sandbox request a Claude token from whoever started the run; Desktop relays it interactively and an API key caller relays it unattended. The token is sent in flight and never stored on PostHog servers. Only PostHog Desktop and API keys can select 'own-subscription'; other callers get a 400. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    claude_model_access?: ModelAccessEnumApi | null
    /** How the Codex runtime pays for model use. 'own-subscription' makes the sandbox fetch a ChatGPT access token from the PostHog API, refreshed from the ChatGPT account the run owner connected in Desktop settings. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    codex_model_access?: ModelAccessEnumApi | null
    /**
     * Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.
     * @nullable
     */
    scheduled_at?: string | null
    /** Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs
     *
     * * `interactive` - interactive
     * * `background` - background */
    mode?: TaskExecutionModeEnumApi
    /**
     * Git branch to checkout in the sandbox
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** ID of a previous run to resume from. Must belong to the same task. */
    resume_from_run_id?: string
    /** Initial or follow-up user message to include in the run prompt. */
    pending_user_message?: string
    /**
     * Identifiers for staged task artifacts that should be attached to the initial run prompt.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
    /** Optional sandbox environment to apply for this cloud run. */
    sandbox_environment_id?: string
    /** Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image. */
    custom_image_id?: string
    /** Whether pull requests for this run should be authored by the user or the bot.
     *
     * * `user` - user
     * * `bot` - bot */
    pr_authorship_mode?: PrAuthorshipModeEnumApi
    /**
     * When true, the cloud run agent pushes its work and opens a draft pull request on completion without waiting for an explicit ask.
     * @nullable
     */
    auto_publish?: boolean | null
    /** High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.
     *
     * * `manual` - manual
     * * `signal_report` - signal_report
     * * `agent` - agent */
    run_source?: RunSourceEnumApi
    /** Optional signal report identifier when this run was started from Inbox. */
    signal_report_id?: string
    /** Agent runtime adapter to launch for this run. Must be 'claude' for Claude runtimes.
     *
     * * `claude` - claude */
    runtime_adapter: ClaudeRuntimeAdapterEnumApi
    /** LLM model identifier to run in the Claude runtime. */
    model: string
    /** Reasoning effort to request for models that expose an effort control.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi
    /** Context window size for models that support the 1M window.
     *
     * * `200k` - 200k
     * * `1m` - 1m */
    context_window?: ContextWindowEnumApi
    /**
     * Enable fast mode for models that support it.
     * @nullable
     */
    fast_mode?: boolean | null
    /** Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens. */
    github_user_token?: string
    /** Initial permission mode for Claude runtimes.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto */
    initial_permission_mode?: InitialPermissionModeEnumApi
}

/**
 * * `codex` - codex
 */
export type CodexRuntimeAdapterEnumApi = (typeof CodexRuntimeAdapterEnumApi)[keyof typeof CodexRuntimeAdapterEnumApi]

export const CodexRuntimeAdapterEnumApi = {
    Codex: 'codex',
} as const

/**
 * * `plan` - plan
 * * `auto` - auto
 * * `read-only` - read-only
 * * `full-access` - full-access
 */
export type CodexTaskRunCreateSchemaInitialPermissionModeEnumApi =
    (typeof CodexTaskRunCreateSchemaInitialPermissionModeEnumApi)[keyof typeof CodexTaskRunCreateSchemaInitialPermissionModeEnumApi]

export const CodexTaskRunCreateSchemaInitialPermissionModeEnumApi = {
    Plan: 'plan',
    Auto: 'auto',
    ReadOnly: 'read-only',
    FullAccess: 'full-access',
} as const

/**
 * Request body for creating a new task run
 */
export interface CodexTaskRunCreateSchemaApi {
    /**
     * Local url-based MCP servers from the creating client (PostHog Desktop) to make available inside the cloud sandbox. Header values are treated as credentials: stored encrypted and never returned by the API.
     * @nullable
     */
    imported_mcp_servers?: ImportedMcpServerApi[] | null
    /**
     * Names of desktop-only MCP servers the creating client (PostHog Desktop) relays into the cloud sandbox over the durable event/command channel. Names only — the server configuration (command, env, URL, headers) never crosses the wire.
     * @nullable
     */
    relayed_mcp_servers?: RelayedMcpServerApi[] | null
    /**
     * Whether rtk command-output compression is enabled for this run. Omitted or null follows the server-side default (enabled); false opts this run out.
     * @nullable
     */
    rtk_enabled?: boolean | null
    /**
     * Whether the Benjamin-Plus token-efficiency instruction applies to this run. Omitted or null lets the server decide from the feature flag; true or false pins the choice for this run.
     * @nullable
     */
    benjamin_enabled?: boolean | null
    /** How the Claude runtime pays for model use. 'own-subscription' makes the sandbox request a Claude token from whoever started the run; Desktop relays it interactively and an API key caller relays it unattended. The token is sent in flight and never stored on PostHog servers. Only PostHog Desktop and API keys can select 'own-subscription'; other callers get a 400. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    claude_model_access?: ModelAccessEnumApi | null
    /** How the Codex runtime pays for model use. 'own-subscription' makes the sandbox fetch a ChatGPT access token from the PostHog API, refreshed from the ChatGPT account the run owner connected in Desktop settings. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    codex_model_access?: ModelAccessEnumApi | null
    /**
     * Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.
     * @nullable
     */
    scheduled_at?: string | null
    /** Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs
     *
     * * `interactive` - interactive
     * * `background` - background */
    mode?: TaskExecutionModeEnumApi
    /**
     * Git branch to checkout in the sandbox
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** ID of a previous run to resume from. Must belong to the same task. */
    resume_from_run_id?: string
    /** Initial or follow-up user message to include in the run prompt. */
    pending_user_message?: string
    /**
     * Identifiers for staged task artifacts that should be attached to the initial run prompt.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
    /** Optional sandbox environment to apply for this cloud run. */
    sandbox_environment_id?: string
    /** Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image. */
    custom_image_id?: string
    /** Whether pull requests for this run should be authored by the user or the bot.
     *
     * * `user` - user
     * * `bot` - bot */
    pr_authorship_mode?: PrAuthorshipModeEnumApi
    /**
     * When true, the cloud run agent pushes its work and opens a draft pull request on completion without waiting for an explicit ask.
     * @nullable
     */
    auto_publish?: boolean | null
    /** High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.
     *
     * * `manual` - manual
     * * `signal_report` - signal_report
     * * `agent` - agent */
    run_source?: RunSourceEnumApi
    /** Optional signal report identifier when this run was started from Inbox. */
    signal_report_id?: string
    /** Agent runtime adapter to launch for this run. Must be 'codex' for Codex runtimes.
     *
     * * `codex` - codex */
    runtime_adapter: CodexRuntimeAdapterEnumApi
    /** LLM model identifier to run in the Codex runtime. */
    model: string
    /** Reasoning effort to request for models that expose an effort control.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi
    /** Context window size for models that support the 1M window.
     *
     * * `200k` - 200k
     * * `1m` - 1m */
    context_window?: ContextWindowEnumApi
    /**
     * Enable fast mode for models that support it.
     * @nullable
     */
    fast_mode?: boolean | null
    /** Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens. */
    github_user_token?: string
    /** Initial permission mode for Codex runtimes.
     *
     * * `plan` - plan
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: CodexTaskRunCreateSchemaInitialPermissionModeEnumApi
}

export interface TaskRunResumeRequestSchemaApi {
    /**
     * Earliest start time for a one-off cloud run, in ISO 8601 format. Must be in the future and within 30 days. Times without an offset use UTC. Omit or send null to start immediately.
     * @nullable
     */
    scheduled_at?: string | null
    model?: string
    reasoning_effort?: ReasoningEffortEnumApi
    /** Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs
     *
     * * `interactive` - interactive
     * * `background` - background */
    mode?: TaskExecutionModeEnumApi
    /**
     * Git branch to checkout in the sandbox
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** ID of a previous run to resume from. Must belong to the same task. */
    resume_from_run_id?: string
    /** Initial or follow-up user message to include in the run prompt. */
    pending_user_message?: string
    /** Optional sandbox environment to apply for this cloud run. */
    sandbox_environment_id?: string
    /** Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image. */
    custom_image_id?: string
    /** Whether pull requests for this run should be authored by the user or the bot.
     *
     * * `user` - user
     * * `bot` - bot */
    pr_authorship_mode?: PrAuthorshipModeEnumApi
    /** High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.
     *
     * * `manual` - manual
     * * `signal_report` - signal_report
     * * `agent` - agent */
    run_source?: RunSourceEnumApi
    /** Optional signal report identifier when this run was started from Inbox. */
    signal_report_id?: string
    /** Optional GitHub user token from PostHog Desktop for user-authored cloud pull requests. Prefer linking GitHub from Settings → Linked accounts so the server can manage tokens; this field remains supported for callers that still manage their own tokens. */
    github_user_token?: string
}

export type TaskRunCreateRequestSchemaApi =
    | ClaudeTaskRunCreateSchemaApi
    | CodexTaskRunCreateSchemaApi
    | TaskRunResumeRequestSchemaApi

/**
 * @nullable
 */
export type TaskRunResponseApiJsonSchema = { [key: string]: unknown } | null

/**
 * The task ``run`` action's response: the refreshed task detail plus the run this call made.
 *
 * ``run`` is the run the call created or activated — the payload a caller reads run-scoped ids
 * from, instead of inferring them from ``latest_run`` (or, worse, the top-level task ``id``).
 */
export interface TaskRunResponseApi {
    id: string
    /** @nullable */
    task_number: number | null
    slug: string
    title: string
    title_manually_set: boolean
    description: string
    origin_product: string
    /** Agent protocol and harness used for this task's runs.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime: TaskRuntimeEnumApi
    /** @nullable */
    repository: string | null
    repositories: string[]
    /** @nullable */
    github_integration: number | null
    /** @nullable */
    github_user_integration: string | null
    /** @nullable */
    signal_report: string | null
    /** @nullable */
    json_schema: TaskRunResponseApiJsonSchema
    internal: boolean
    archived: boolean
    /** @nullable */
    archived_at: string | null
    /** Latest run details for this task */
    latest_run?: TaskRunDetailDTOApi | null
    /** @nullable */
    created_at?: string | null
    /** @nullable */
    updated_at?: string | null
    /** @nullable */
    last_activity_at?: string | null
    created_by?: TaskUserBasicInfoApi | null
    /** @nullable */
    ci_prompt: string | null
    /** @nullable */
    channel?: string | null
    readonly slack_thread_references: readonly SlackThreadReferenceDTOApi[]
    /**
     * Stable key of the server-side flow that created this task, e.g. `desktop_onboarding_session:<user_id>`. Null for tasks people create themselves.
     * @nullable
     */
    origin_key?: string | null
    /** First-party PostHog client that created this task.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web */
    client_provenance?: TaskClientProvenanceEnumApi | null
    /** Client the latest person turn on this task came from. Null when no turn came from a known client.
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web
     * * `slack` - Slack */
    last_client?: TaskClientEnumApi | null
    /**
     * When the latest person turn from `last_client` arrived.
     * @nullable
     */
    last_client_at?: string | null
    /**
     * GitLab integration for a task in a GitLab project. Null for GitHub tasks and tasks without a repository.
     * @nullable
     */
    repository_integration?: number | null
    /** Where the task is now. `queued` waits for a sandbox, `running` has a live run, `idle` can be woken by a follow-up and `done` is finished. Null on older tasks that have not been filled in yet.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done */
    status?: TaskStatusEnumApi | null
    /** Why the task stopped. Set only when `status` is `idle` or `done`.
     *
     * * `turn_closed` - Turn closed
     * * `user_stopped` - User stopped
     * * `provision_failed` - Provision failed
     * * `unexpected_failure` - Unexpected failure
     * * `timed_out` - Timed out
     * * `budget_spent` - Budget spent
     * * `credit_spent` - Credit spent
     * * `access_changed` - Access changed
     * * `finished` - Finished
     * * `closed` - Closed
     * * `cancelled` - Cancelled */
    status_reason?: TaskStatusReasonEnumApi | null
    /**
     * Message shown next to `status_reason`, such as the error from a failed run.
     * @nullable
     */
    status_detail?: string | null
    /** Error returned when the run could not start. */
    run_error?: string
    /** The run this call created or activated. Read run-scoped ids from here — `run.id` is the id the run's stream and command endpoints take, while the top-level `id` is the task's. Set on every 200; when `run_error` is also set, the run exists but its workflow did not start. */
    run?: TaskRunDetailDTOApi | null
}

/**
 * * `plan` - plan
 * * `context` - context
 * * `reference` - reference
 * * `output` - output
 * * `artifact` - artifact
 * * `tree_snapshot` - tree_snapshot
 * * `user_attachment` - user_attachment
 * * `skill_bundle` - skill_bundle
 */
export type TaskRunArtifactTypeEnumApi = (typeof TaskRunArtifactTypeEnumApi)[keyof typeof TaskRunArtifactTypeEnumApi]

export const TaskRunArtifactTypeEnumApi = {
    Plan: 'plan',
    Context: 'context',
    Reference: 'reference',
    Output: 'output',
    Artifact: 'artifact',
    TreeSnapshot: 'tree_snapshot',
    UserAttachment: 'user_attachment',
    SkillBundle: 'skill_bundle',
} as const

export interface TaskStagedArtifactFinalizeUploadApi {
    /** Stable identifier returned by the staged prepare upload endpoint */
    id: string
    /**
     * File name associated with the staged artifact
     * @maxLength 255
     */
    name: string
    /** Classification for the artifact
     *
     * * `plan` - plan
     * * `context` - context
     * * `reference` - reference
     * * `output` - output
     * * `artifact` - artifact
     * * `tree_snapshot` - tree_snapshot
     * * `user_attachment` - user_attachment
     * * `skill_bundle` - skill_bundle */
    type: TaskRunArtifactTypeEnumApi
    /**
     * Optional source label for the artifact, such as agent_output or user_attachment
     * @maxLength 64
     */
    source?: string
    /**
     * S3 object key returned by the prepare step
     * @maxLength 500
     */
    storage_path: string
    /**
     * Optional MIME type recorded for the artifact
     * @maxLength 255
     */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
}

export interface TaskStagedArtifactsFinalizeUploadRequestApi {
    /** Array of staged artifacts to finalize after upload */
    artifacts: TaskStagedArtifactFinalizeUploadApi[]
}

export interface TaskStagedArtifactsFinalizeUploadResponseApi {
    /** Finalized staged artifacts available for attachment to a new run */
    artifacts: TaskRunArtifactResponseApi[]
}

export interface TaskStagedArtifactPrepareUploadApi {
    /**
     * File name to associate with the staged artifact
     * @maxLength 255
     */
    name: string
    /** Classification for the artifact
     *
     * * `plan` - plan
     * * `context` - context
     * * `reference` - reference
     * * `output` - output
     * * `artifact` - artifact
     * * `tree_snapshot` - tree_snapshot
     * * `user_attachment` - user_attachment
     * * `skill_bundle` - skill_bundle */
    type: TaskRunArtifactTypeEnumApi
    /**
     * Optional source label for the artifact, such as agent_output or user_attachment
     * @maxLength 64
     */
    source?: string
    /**
     * Expected upload size in bytes (max 31457280 bytes)
     * @minimum 1
     * @maximum 31457280
     */
    size: number
    /**
     * Optional MIME type for the artifact upload
     * @maxLength 255
     */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
}

export interface TaskStagedArtifactsPrepareUploadRequestApi {
    /** Array of staged artifacts to prepare before creating a run */
    artifacts: TaskStagedArtifactPrepareUploadApi[]
}

/**
 * Form fields that must be submitted verbatim with the file upload
 */
export type S3PresignedPostApiFields = { [key: string]: string }

export interface S3PresignedPostApi {
    /** Presigned S3 POST URL */
    url: string
    /** Form fields that must be submitted verbatim with the file upload */
    fields: S3PresignedPostApiFields
}

export interface TaskStagedArtifactPrepareUploadResponseApi {
    /** Stable identifier for the prepared staged artifact within this task */
    id: string
    /** Artifact file name */
    name: string
    /** Artifact classification (plan, context, etc.) */
    type: string
    /** Source of the artifact, such as agent_output or user_attachment */
    source?: string
    /** Expected upload size in bytes */
    size: number
    /** Optional MIME type */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
    /** S3 object key reserved for the staged artifact */
    storage_path: string
    /** Presigned POST expiry in seconds */
    expires_in: number
    /** Presigned S3 POST configuration for uploading the file */
    presigned_post: S3PresignedPostApi
}

export interface TaskStagedArtifactsPrepareUploadResponseApi {
    /** Prepared staged uploads for the requested artifacts */
    artifacts: TaskStagedArtifactPrepareUploadResponseApi[]
}

export interface TaskUsageResponseApi {
    /** Estimated model cost attributed to this task in US dollars. */
    token_cost_usd: number
    /** Estimated cloud compute cost attributed to this task in US dollars. */
    compute_cost_usd: number
    /** Estimated total cost attributed to this task in US dollars. */
    total_cost_usd: number
}

/**
 * Request body for warming a successor to an existing terminal task run.
 */
export interface WarmTaskResumeRequestApi {
    /** ID of the task's latest terminal run whose snapshot and conversation should be resumed. */
    resume_from_run_id: string
    /** Agent runtime adapter to start before the next message is submitted.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi
    /** LLM model to start before the next message is submitted. */
    model?: string
    /** Reasoning effort to apply when the warmed successor receives its first message.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi
    /** Initial permission mode for the warmed successor's agent session.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi
}

/**
 * Response for a successfully warmed successor run on an existing task.
 */
export interface WarmTaskResumeResponseApi {
    /** ID of the existing task being resumed. */
    task_id: string
    /** ID of the idling successor run that submit will activate. */
    run_id: string
}

export interface PaginatedTaskRunDetailDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TaskRunDetailDTOApi[]
}

/**
 * * `local` - local
 * * `cloud` - cloud
 */
export type RunEnvironmentEnumApi = (typeof RunEnvironmentEnumApi)[keyof typeof RunEnvironmentEnumApi]

export const RunEnvironmentEnumApi = {
    Local: 'local',
    Cloud: 'cloud',
} as const

/**
 * * `manual` - manual
 * * `signal_report` - signal_report
 */
export type TaskBootstrapRunSourceEnumApi =
    (typeof TaskBootstrapRunSourceEnumApi)[keyof typeof TaskBootstrapRunSourceEnumApi]

export const TaskBootstrapRunSourceEnumApi = {
    Manual: 'manual',
    SignalReport: 'signal_report',
} as const

/**
 * Request body for creating a task run without starting execution yet.
 */
export interface TaskRunBootstrapCreateRequestApi {
    /**
     * Local url-based MCP servers from the creating client (PostHog Desktop) to make available inside the cloud sandbox. Header values are treated as credentials: stored encrypted and never returned by the API.
     * @nullable
     */
    imported_mcp_servers?: ImportedMcpServerApi[] | null
    /**
     * Names of desktop-only MCP servers the creating client (PostHog Desktop) relays into the cloud sandbox over the durable event/command channel. Names only — the server configuration (command, env, URL, headers) never crosses the wire.
     * @nullable
     */
    relayed_mcp_servers?: RelayedMcpServerApi[] | null
    /**
     * Whether rtk command-output compression is enabled for this run. Omitted or null follows the server-side default (enabled); false opts this run out.
     * @nullable
     */
    rtk_enabled?: boolean | null
    /**
     * Whether the Benjamin-Plus token-efficiency instruction applies to this run. Omitted or null lets the server decide from the feature flag; true or false pins the choice for this run.
     * @nullable
     */
    benjamin_enabled?: boolean | null
    /** How the Claude runtime pays for model use. 'own-subscription' makes the sandbox request a Claude token from whoever started the run; Desktop relays it interactively and an API key caller relays it unattended. The token is sent in flight and never stored on PostHog servers. Only PostHog Desktop and API keys can select 'own-subscription'; other callers get a 400. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    claude_model_access?: ModelAccessEnumApi | null
    /** How the Codex runtime pays for model use. 'own-subscription' makes the sandbox fetch a ChatGPT access token from the PostHog API, refreshed from the ChatGPT account the run owner connected in Desktop settings. If omitted or null, resumed runs keep their billing choice and new runs use the PostHog gateway.
     *
     * * `posthog-gateway` - posthog-gateway
     * * `own-subscription` - own-subscription */
    codex_model_access?: ModelAccessEnumApi | null
    /** Execution environment for the new run. Use 'cloud' for remote sandbox runs and 'local' for desktop sessions.
     *
     * * `local` - local
     * * `cloud` - cloud */
    environment?: RunEnvironmentEnumApi
    /** Execution mode: 'interactive' for user-connected runs, 'background' for autonomous runs
     *
     * * `interactive` - interactive
     * * `background` - background */
    mode?: TaskExecutionModeEnumApi
    /**
     * Git branch to checkout in the sandbox
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** Optional sandbox environment to apply for this cloud run. */
    sandbox_environment_id?: string
    /** Optional custom base image for this cloud run's sandbox (Modal VM runtime only); takes precedence over the environment's image. */
    custom_image_id?: string
    /** Whether pull requests for this run should be authored by the user or the bot.
     *
     * * `user` - user
     * * `bot` - bot */
    pr_authorship_mode?: PrAuthorshipModeEnumApi
    /**
     * When true, the cloud run agent pushes its work and opens a draft pull request on completion without waiting for an explicit ask.
     * @nullable
     */
    auto_publish?: boolean | null
    /** High-level source that triggered this run, used to distinguish manual and signal-based cloud runs.
     *
     * * `manual` - manual
     * * `signal_report` - signal_report */
    run_source?: TaskBootstrapRunSourceEnumApi
    /** Optional signal report identifier when this run was started from Inbox. */
    signal_report_id?: string
    /** Agent runtime adapter to launch for this run. Use 'claude' for the Claude runtime or 'codex' for the Codex runtime.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi
    /** LLM model identifier to run in the selected runtime. */
    model?: string
    /** Reasoning effort to request for models that expose an effort control.
     *
     * * `off` - off
     * * `minimal` - minimal
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: TaskRunReasoningEffortEnumApi
    /** Context window size for models that support the 1M window.
     *
     * * `200k` - 200k
     * * `1m` - 1m */
    context_window?: ContextWindowEnumApi
    /**
     * Enable fast mode for models that support it.
     * @nullable
     */
    fast_mode?: boolean | null
    /** Ephemeral GitHub user token from PostHog Desktop for user-authored cloud pull requests. */
    github_user_token?: string
    /** Initial permission mode for the agent session. Claude runtimes accept PostHog permission presets like 'plan'. Codex runtimes accept native Codex modes like 'plan', 'auto', and 'read-only'.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi
}

/**
 * State of the run
 */
export type PatchedTaskRunUpdateApiState = { [key: string]: unknown }

/**
 * State keys whose value to append to the list stored at that key, atomically under the row lock. Use instead of sending the whole list back through `state`, which loses concurrent appends to a read-modify-write race.
 */
export type PatchedTaskRunUpdateApiStateAppend = { [key: string]: unknown }

/**
 * * `not_started` - not_started
 * * `queued` - queued
 * * `in_progress` - in_progress
 * * `completed` - completed
 * * `failed` - failed
 * * `cancelled` - cancelled
 */
export type RunStatusEnumApi = (typeof RunStatusEnumApi)[keyof typeof RunStatusEnumApi]

export const RunStatusEnumApi = {
    NotStarted: 'not_started',
    Queued: 'queued',
    InProgress: 'in_progress',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

/**
 * * `agent_reported` - agent_reported
 * * `agent_server_crash` - agent_server_crash
 * * `agent_declined` - agent_declined
 * * `output_parse_failed` - output_parse_failed
 * * `poll_timeout` - poll_timeout
 * * `pi_runtime_error` - pi_runtime_error
 * * `upstream_stream_terminated` - upstream_stream_terminated
 * * `upstream_connection_error` - upstream_connection_error
 * * `upstream_timeout` - upstream_timeout
 * * `upstream_provider_failure` - upstream_provider_failure
 * * `upstream_rate_limited` - upstream_rate_limited
 * * `upstream_request_rejected` - upstream_request_rejected
 * * `content_block_rejection` - content_block_rejection
 * * `turn_ended_without_response` - turn_ended_without_response
 * * `subscription_usage_limit` - subscription_usage_limit
 * * `task_spend_limit` - task_spend_limit
 * * `gateway_usage_limit` - gateway_usage_limit
 * * `agent_error` - agent_error
 * * `ActiveSessionCapError` - ActiveSessionCapError
 */
export type ErrorTypeEnumApi = (typeof ErrorTypeEnumApi)[keyof typeof ErrorTypeEnumApi]

export const ErrorTypeEnumApi = {
    AgentReported: 'agent_reported',
    AgentServerCrash: 'agent_server_crash',
    AgentDeclined: 'agent_declined',
    OutputParseFailed: 'output_parse_failed',
    PollTimeout: 'poll_timeout',
    PiRuntimeError: 'pi_runtime_error',
    UpstreamStreamTerminated: 'upstream_stream_terminated',
    UpstreamConnectionError: 'upstream_connection_error',
    UpstreamTimeout: 'upstream_timeout',
    UpstreamProviderFailure: 'upstream_provider_failure',
    UpstreamRateLimited: 'upstream_rate_limited',
    UpstreamRequestRejected: 'upstream_request_rejected',
    ContentBlockRejection: 'content_block_rejection',
    TurnEndedWithoutResponse: 'turn_ended_without_response',
    SubscriptionUsageLimit: 'subscription_usage_limit',
    TaskSpendLimit: 'task_spend_limit',
    GatewayUsageLimit: 'gateway_usage_limit',
    AgentError: 'agent_error',
    ActiveSessionCapError: 'ActiveSessionCapError',
} as const

export interface PatchedTaskRunUpdateApi {
    /** Current execution status
     *
     * * `not_started` - not_started
     * * `queued` - queued
     * * `in_progress` - in_progress
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    status?: RunStatusEnumApi
    /**
     * Git branch name to associate with the task
     * @nullable
     */
    branch?: string | null
    /**
     * Current stage of the run (e.g. research, plan, build)
     * @nullable
     */
    stage?: string | null
    /** Output from the run */
    output?: unknown
    /** State of the run */
    state?: PatchedTaskRunUpdateApiState
    /** State keys to remove atomically before applying any state updates. */
    state_remove_keys?: string[]
    /** State keys whose value to append to the list stored at that key, atomically under the row lock. Use instead of sending the whole list back through `state`, which loses concurrent appends to a read-modify-write race. */
    state_append?: PatchedTaskRunUpdateApiStateAppend
    /**
     * Error message if execution failed
     * @nullable
     */
    error_message?: string | null
    /** Why the run failed, set by the caller that marked it failed.
     *
     * * `agent_reported` - agent_reported
     * * `agent_server_crash` - agent_server_crash
     * * `agent_declined` - agent_declined
     * * `output_parse_failed` - output_parse_failed
     * * `poll_timeout` - poll_timeout
     * * `pi_runtime_error` - pi_runtime_error
     * * `upstream_stream_terminated` - upstream_stream_terminated
     * * `upstream_connection_error` - upstream_connection_error
     * * `upstream_timeout` - upstream_timeout
     * * `upstream_provider_failure` - upstream_provider_failure
     * * `upstream_rate_limited` - upstream_rate_limited
     * * `upstream_request_rejected` - upstream_request_rejected
     * * `content_block_rejection` - content_block_rejection
     * * `turn_ended_without_response` - turn_ended_without_response
     * * `subscription_usage_limit` - subscription_usage_limit
     * * `task_spend_limit` - task_spend_limit
     * * `gateway_usage_limit` - gateway_usage_limit
     * * `agent_error` - agent_error
     * * `ActiveSessionCapError` - ActiveSessionCapError */
    error_type?: ErrorTypeEnumApi | null
}

/**
 * * `orient` - orient
 * * `explore` - explore
 * * `gather` - gather
 * * `produce` - produce
 * * `verify` - verify
 * * `setup_env` - setup_env
 * * `ship` - ship
 * * `wait` - wait
 * * `operate` - operate
 * * `deliver` - deliver
 */
export type TaskAnalysisGoalKindEnumApi = (typeof TaskAnalysisGoalKindEnumApi)[keyof typeof TaskAnalysisGoalKindEnumApi]

export const TaskAnalysisGoalKindEnumApi = {
    Orient: 'orient',
    Explore: 'explore',
    Gather: 'gather',
    Produce: 'produce',
    Verify: 'verify',
    SetupEnv: 'setup_env',
    Ship: 'ship',
    Wait: 'wait',
    Operate: 'operate',
    Deliver: 'deliver',
} as const

/**
 * * `worked` - worked
 * * `failed` - failed
 * * `abandoned` - abandoned
 * * `unknown` - unknown
 */
export type TaskAnalysisOutcomeEnumApi = (typeof TaskAnalysisOutcomeEnumApi)[keyof typeof TaskAnalysisOutcomeEnumApi]

export const TaskAnalysisOutcomeEnumApi = {
    Worked: 'worked',
    Failed: 'failed',
    Abandoned: 'abandoned',
    Unknown: 'unknown',
} as const

/**
 * * `missing_binary` - missing_binary
 * * `missing_package` - missing_package
 * * `service_down` - service_down
 * * `missing_build_artifact` - missing_build_artifact
 * * `missing_credential` - missing_credential
 * * `memory_limit` - memory_limit
 * * `network` - network
 * * `shallow_git` - shallow_git
 * * `tool_error` - tool_error
 * * `tool_syntax` - tool_syntax
 * * `api_error` - api_error
 * * `missing_flag` - missing_flag
 * * `unclear_instructions` - unclear_instructions
 * * `user_redirect` - user_redirect
 */
export type TaskAnalysisBlockerKindEnumApi =
    (typeof TaskAnalysisBlockerKindEnumApi)[keyof typeof TaskAnalysisBlockerKindEnumApi]

export const TaskAnalysisBlockerKindEnumApi = {
    MissingBinary: 'missing_binary',
    MissingPackage: 'missing_package',
    ServiceDown: 'service_down',
    MissingBuildArtifact: 'missing_build_artifact',
    MissingCredential: 'missing_credential',
    MemoryLimit: 'memory_limit',
    Network: 'network',
    ShallowGit: 'shallow_git',
    ToolError: 'tool_error',
    ToolSyntax: 'tool_syntax',
    ApiError: 'api_error',
    MissingFlag: 'missing_flag',
    UnclearInstructions: 'unclear_instructions',
    UserRedirect: 'user_redirect',
} as const

/**
 * One activity record from a task-run analysis: what the agent tried, how it went, and what blocked it.
 */
export interface TaskRunAnalysisActivityRequestApi {
    /** Which kind of work the agent did in this span.
     *
     * * `orient` - orient
     * * `explore` - explore
     * * `gather` - gather
     * * `produce` - produce
     * * `verify` - verify
     * * `setup_env` - setup_env
     * * `ship` - ship
     * * `wait` - wait
     * * `operate` - operate
     * * `deliver` - deliver */
    goal_kind: TaskAnalysisGoalKindEnumApi
    /**
     * What the agent tried, in 3 to 8 words.
     * @minLength 3
     * @maxLength 80
     */
    goal: string
    /** How the activity ended for the agent.
     *
     * * `worked` - worked
     * * `failed` - failed
     * * `abandoned` - abandoned
     * * `unknown` - unknown */
    outcome: TaskAnalysisOutcomeEnumApi
    /** What stopped the agent, when something did. Omit for healthy work.
     *
     * * `missing_binary` - missing_binary
     * * `missing_package` - missing_package
     * * `service_down` - service_down
     * * `missing_build_artifact` - missing_build_artifact
     * * `missing_credential` - missing_credential
     * * `memory_limit` - memory_limit
     * * `network` - network
     * * `shallow_git` - shallow_git
     * * `tool_error` - tool_error
     * * `tool_syntax` - tool_syntax
     * * `api_error` - api_error
     * * `missing_flag` - missing_flag
     * * `unclear_instructions` - unclear_instructions
     * * `user_redirect` - user_redirect */
    blocker_kind?: TaskAnalysisBlockerKindEnumApi | null
    /**
     * The exact binary, package, service, file, flag, or error the blocker names. Required with blocker_kind.
     * @maxLength 120
     * @nullable
     */
    blocker_name?: string | null
    /**
     * The command or step that removed the blocker, when the agent found one. Requires blocker_kind.
     * @maxLength 300
     * @nullable
     */
    repair?: string | null
    /**
     * One exact quote from the run log inside the activity's line range.
     * @minLength 10
     * @maxLength 200
     */
    evidence: string
    /**
     * First log line of the activity, 1-based.
     * @minimum 1
     */
    start_line: number
    /**
     * Last log line of the activity, 1-based.
     * @minimum 1
     */
    end_line: number
    /**
     * Distinct tool calls started inside the line range.
     * @minimum 0
     */
    tool_calls: number
    /**
     * Tool calls started inside the line range that ended as failed.
     * @minimum 0
     */
    failed_calls: number
    /**
     * Wall-clock seconds from the last timestamp before the line range to the last timestamp inside it.
     * @minimum 0
     */
    seconds: number
    /**
     * Sum of the gaps longer than 4 minutes between those consecutive timestamps.
     * @minimum 0
     */
    idle_seconds: number
    /**
     * Command heads run in the activity, in order, adjacent duplicates removed.
     * @maxItems 24
     * @items.minLength 1
     * @items.maxLength 60
     */
    commands?: string[]
    /**
     * Skills, AGENTS.md files, templates, and wiki pages the agent read in the activity.
     * @maxItems 20
     * @items.minLength 1
     * @items.maxLength 200
     */
    guidance_read?: string[]
}

export interface TaskRunAnalysisActivityResponseApi {
    /** Zero-based position of the stored activity on the run. */
    activity_index: number
}

export interface TaskRunAnalyzeResponseApi {
    /** Id of the analysis task to navigate to. */
    analysis_task_id: string
    /** True when a new analysis task was created; false when an existing analysis for this run was returned. */
    created: boolean
}

export type TaskRunAppendLogRequestApiEntriesItem = { [key: string]: unknown }

export interface TaskRunAppendLogRequestApi {
    /** Array of log entry dictionaries to append */
    entries: TaskRunAppendLogRequestApiEntriesItem[]
}

/**
 * * `utf-8` - utf-8
 * * `base64` - base64
 */
export type ContentEncodingEnumApi = (typeof ContentEncodingEnumApi)[keyof typeof ContentEncodingEnumApi]

export const ContentEncodingEnumApi = {
    Utf8: 'utf-8',
    Base64: 'base64',
} as const

export interface TaskRunArtifactUploadApi {
    /**
     * File name to associate with the artifact
     * @maxLength 255
     */
    name: string
    /** Classification for the artifact
     *
     * * `plan` - plan
     * * `context` - context
     * * `reference` - reference
     * * `output` - output
     * * `artifact` - artifact
     * * `tree_snapshot` - tree_snapshot
     * * `user_attachment` - user_attachment
     * * `skill_bundle` - skill_bundle */
    type: TaskRunArtifactTypeEnumApi
    /**
     * Optional source label for the artifact, such as agent_output or user_attachment
     * @maxLength 64
     */
    source?: string
    /** Artifact contents encoded according to content_encoding. Artifacts above 14 MB must use prepare_upload instead. */
    content: string
    /** Encoding used for content. Use base64 for binary files and utf-8 for text payloads.
     *
     * * `utf-8` - utf-8
     * * `base64` - base64 */
    content_encoding?: ContentEncodingEnumApi
    /**
     * Optional MIME type for the artifact
     * @maxLength 255
     */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
}

export interface TaskRunArtifactsUploadRequestApi {
    /** Array of artifacts to upload */
    artifacts: TaskRunArtifactUploadApi[]
}

export interface TaskRunArtifactsUploadResponseApi {
    /** Updated list of artifacts on the run */
    artifacts: TaskRunArtifactResponseApi[]
}

export interface TaskRunArtifactPreviewResponseApi {
    /** Short-lived URL for the isolated HTML preview */
    url: string
    /** Whether the caller can request a preview that runs scripts. False when whoever wrote this artifact version had limited network access, or when the version has no record of it. */
    scripts_available: boolean
}

export interface TaskRunArtifactsDismissRequestApi {
    /**
     * Manifest ids of the artifacts to update. Pass every version of a file together so the whole file is dismissed rather than a single upload of it.
     * @maxItems 100
     * @items.maxLength 128
     */
    artifact_ids: string[]
    /** True to hide the artifacts from clients, false to show them again. */
    dismissed?: boolean
}

export interface TaskRunArtifactsDismissResponseApi {
    /** Updated list of artifacts on the run */
    artifacts: TaskRunArtifactResponseApi[]
}

export interface TaskRunArtifactPresignRequestApi {
    /**
     * S3 storage path returned in the artifact manifest
     * @maxLength 500
     */
    storage_path: string
}

export interface TaskRunArtifactFinalizeUploadApi {
    /** Stable identifier returned by the prepare upload endpoint */
    id: string
    /**
     * File name associated with the artifact
     * @maxLength 255
     */
    name: string
    /** Classification for the artifact
     *
     * * `plan` - plan
     * * `context` - context
     * * `reference` - reference
     * * `output` - output
     * * `artifact` - artifact
     * * `tree_snapshot` - tree_snapshot
     * * `user_attachment` - user_attachment
     * * `skill_bundle` - skill_bundle */
    type: TaskRunArtifactTypeEnumApi
    /**
     * Optional source label for the artifact, such as agent_output or user_attachment
     * @maxLength 64
     */
    source?: string
    /**
     * S3 object key returned by the prepare step
     * @maxLength 500
     */
    storage_path: string
    /**
     * Optional MIME type recorded for the artifact
     * @maxLength 255
     */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
    /**
     * ID of the artifact in the same run that this file edits. An HTML edit can run scripts only when its base artifact can.
     * @maxLength 255
     */
    base_artifact_id?: string
}

export interface TaskRunArtifactsFinalizeUploadRequestApi {
    /** Array of uploaded artifacts to finalize */
    artifacts: TaskRunArtifactFinalizeUploadApi[]
}

export interface TaskRunArtifactsFinalizeUploadResponseApi {
    /** Updated list of artifacts on the run */
    artifacts: TaskRunArtifactResponseApi[]
}

export interface TaskRunArtifactPrepareUploadApi {
    /**
     * File name to associate with the artifact
     * @maxLength 255
     */
    name: string
    /** Classification for the artifact
     *
     * * `plan` - plan
     * * `context` - context
     * * `reference` - reference
     * * `output` - output
     * * `artifact` - artifact
     * * `tree_snapshot` - tree_snapshot
     * * `user_attachment` - user_attachment
     * * `skill_bundle` - skill_bundle */
    type: TaskRunArtifactTypeEnumApi
    /**
     * Optional source label for the artifact, such as agent_output or user_attachment
     * @maxLength 64
     */
    source?: string
    /**
     * Expected upload size in bytes (max 31457280 bytes)
     * @minimum 1
     * @maximum 31457280
     */
    size: number
    /**
     * Optional MIME type for the artifact upload
     * @maxLength 255
     */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
}

export interface TaskRunArtifactsPrepareUploadRequestApi {
    /** Array of artifacts to prepare */
    artifacts: TaskRunArtifactPrepareUploadApi[]
}

export interface TaskRunArtifactPrepareUploadResponseApi {
    /** Stable identifier for the prepared artifact within this run */
    id: string
    /** Artifact file name */
    name: string
    /** Artifact classification (plan, context, etc.) */
    type: string
    /** Source of the artifact, such as agent_output or user_attachment */
    source?: string
    /** Expected upload size in bytes */
    size: number
    /** Optional MIME type */
    content_type?: string
    /** Skill bundle metadata, required when the artifact type is skill_bundle. */
    metadata?: TaskRunSkillBundleMetadataApi
    /** S3 object key reserved for the artifact */
    storage_path: string
    /** Presigned POST expiry in seconds */
    expires_in: number
    /** Presigned S3 POST configuration for uploading the file */
    presigned_post: S3PresignedPostApi
}

export interface TaskRunArtifactsPrepareUploadResponseApi {
    /** Prepared uploads for the requested artifacts */
    artifacts: TaskRunArtifactPrepareUploadResponseApi[]
}

export interface TaskRunArtifactPresignResponseApi {
    /** Presigned URL for downloading the artifact */
    url: string
    /** URL expiry in seconds */
    expires_in: number
}

export interface TaskRunPostHogReferenceApi {
    /**
     * Fallback display name for the referenced object.
     * @maxLength 255
     */
    name: string
    /** PostHog object kind used to resolve the reference.
     *
     * * `insight` - insight
     * * `hogql` - hogql
     * * `dashboard` - dashboard
     * * `error` - error
     * * `replay` - replay
     * * `flag` - flag
     * * `experiment` - experiment
     * * `survey` - survey
     * * `ticket` - ticket
     * * `report` - report
     * * `trace` - trace
     * * `eval` - eval
     * * `event` - event
     * * `cohort` - cohort
     * * `action` - action
     * * `person` - person */
    object_kind: ObjectKindEnumApi
    /**
     * Exact PostHog object identifier, flag key, event name, or SQL query.
     * @maxLength 16384
     */
    object_id: string
    /**
     * Stable identifier of the completed assistant message containing the reference.
     * @maxLength 255
     */
    source_message_id: string
}

export interface TaskRunPostHogReferencesRequestApi {
    /**
     * PostHog object references extracted from one completed assistant message.
     * @maxItems 50
     */
    references: TaskRunPostHogReferenceApi[]
}

export interface TaskRunPostHogReferencesResponseApi {
    /** Updated list of artifacts on the run. */
    artifacts: TaskRunArtifactResponseApi[]
}

export interface TaskRunCancelRequestApi {
    /**
     * Optional reason for the cancellation, recorded on the run and shown to run watchers.
     * @maxLength 500
     * @nullable
     */
    reason?: string | null
    /** Cancel only while the run is still a warm sandbox awaiting its first message. A run that has since received one is left alone and returned unchanged. Set this when handing a warm sandbox back, so a release that races a submit cannot stop the run that submit started. */
    only_if_awaiting_first_message?: boolean
}

/**
 * Parameters for the command
 */
export type TaskRunCommandRequestApiParams = { [key: string]: unknown }

/**
 * * `2.0` - 2.0
 */
export type JsonrpcEnumApi = (typeof JsonrpcEnumApi)[keyof typeof JsonrpcEnumApi]

export const JsonrpcEnumApi = {
    '20': '2.0',
} as const

/**
 * * `user_message` - user_message
 * * `cancel` - cancel
 * * `close` - close
 * * `permission_response` - permission_response
 * * `set_config_option` - set_config_option
 * * `mcp_response` - mcp_response
 * * `credential_response` - credential_response
 * * `pi/rpc` - pi/rpc
 * * `queue_get` - queue_get
 * * `queue_clear` - queue_clear
 * * `side_question` - side_question
 */
export type TaskRunCommandRequestMethodEnumApi =
    (typeof TaskRunCommandRequestMethodEnumApi)[keyof typeof TaskRunCommandRequestMethodEnumApi]

export const TaskRunCommandRequestMethodEnumApi = {
    UserMessage: 'user_message',
    Cancel: 'cancel',
    Close: 'close',
    PermissionResponse: 'permission_response',
    SetConfigOption: 'set_config_option',
    McpResponse: 'mcp_response',
    CredentialResponse: 'credential_response',
    PiRpc: 'pi/rpc',
    QueueGet: 'queue_get',
    QueueClear: 'queue_clear',
    SideQuestion: 'side_question',
} as const

/**
 * JSON-RPC request to send a command to the agent server in the sandbox.
 */
export interface TaskRunCommandRequestApi {
    /** JSON-RPC version, must be '2.0'
     *
     * * `2.0` - 2.0 */
    jsonrpc: JsonrpcEnumApi
    /** Command method to execute on the agent server
     *
     * * `user_message` - user_message
     * * `cancel` - cancel
     * * `close` - close
     * * `permission_response` - permission_response
     * * `set_config_option` - set_config_option
     * * `mcp_response` - mcp_response
     * * `credential_response` - credential_response
     * * `pi/rpc` - pi/rpc
     * * `queue_get` - queue_get
     * * `queue_clear` - queue_clear
     * * `side_question` - side_question */
    method: TaskRunCommandRequestMethodEnumApi
    /** Parameters for the command */
    params?: TaskRunCommandRequestApiParams
    /** Optional JSON-RPC request ID (string or number) */
    id?: unknown
}

/**
 * JSON-RPC error details, including failures returned with HTTP 200
 */
export type TaskRunCommandResponseApiError = { [key: string]: unknown }

/**
 * Response from the agent server command endpoint.
 */
export interface TaskRunCommandResponseApi {
    /** JSON-RPC version */
    jsonrpc: string
    /** Request ID echoed back (string or number) */
    id?: unknown
    /** Command result. Permission responses confirm acceptance only with resolved=true. */
    result?: unknown
    /** JSON-RPC error details, including failures returned with HTTP 200 */
    error?: TaskRunCommandResponseApiError
}

/**
 * * `posthog_code` - PostHog Desktop credits
 * * `ai_credits` - PostHog AI credits
 */
export type ComputeBillingMeterEnumApi = (typeof ComputeBillingMeterEnumApi)[keyof typeof ComputeBillingMeterEnumApi]

export const ComputeBillingMeterEnumApi = {
    PosthogCode: 'posthog_code',
    AiCredits: 'ai_credits',
} as const

export interface TaskRunComputeUsageResponseApi {
    /** Estimated sandbox compute cost of this run that billing_meter bills, in US dollars. Zero when billing_meter is null. */
    compute_cost_usd: number
    /** Credits meter that bills this run's compute: posthog_code is PostHog Desktop credits, ai_credits is PostHog AI credits. Null when no meter bills compute for the task's origin.
     *
     * * `posthog_code` - PostHog Desktop credits
     * * `ai_credits` - PostHog AI credits */
    billing_meter: ComputeBillingMeterEnumApi | null
}

/**
 * Response containing a JWT token for direct sandbox connection
 */
export interface ConnectionTokenResponseApi {
    /** JWT token for authenticating with the sandbox */
    token: string
}

export type TaskRunLogPageResponseApiEntriesItem = { [key: string]: unknown }

export interface TaskRunLogPageResponseApi {
    /** The log entries of the page, oldest first. An entry that is not valid JSON is unparseable_line. */
    entries: TaskRunLogPageResponseApiEntriesItem[]
    /** The index of the first returned entry. */
    offset: number
    /** The number of entries in the log, counting only the matching entries when a filter is given. */
    count: number
}

export interface TaskRunRelayMessageRequestApi {
    /**
     * Joined message body. Used when text_parts is absent.
     * @maxLength 10000
     */
    text: string
    /**
     * Id of the user message this turn answers, when the agent-server echoes it.
     * @maxLength 128
     * @nullable
     */
    message_id?: string | null
    /**
     * Ordered assistant text blocks. When present, the last non-empty entry is posted instead of text.
     * @items.maxLength 10000
     */
    text_parts?: string[]
    /**
     * AI observability trace id of the turn that wrote this answer, when the sandbox reported one.
     * @nullable
     */
    trace_id?: string | null
}

export interface TaskRunRelayMessageResponseApi {
    /** Relay status: 'accepted' or 'skipped' */
    status: string
    /** Relay workflow ID when accepted */
    relay_id?: string
}

export interface PatchedTaskRunSetOutputRequestApi {
    /** Output data from the run. Validated against the task's json_schema if one is set. */
    output?: unknown
}

export interface PatchedTaskRunSetSummaryRequestApi {
    /**
     * Complete running summary that replaces the prior summary.
     * @maxLength 1500
     */
    summary?: string
    /**
     * Complete set of slug tags that replaces the prior tags. The agent chooses the tags. Omit the field to keep the current tags. Send an empty list to remove them.
     * @maxItems 10
     * @items.maxLength 50
     * @items.pattern ^[a-z0-9]+(?:-[a-z0-9]+)*$(?!\n)
     */
    tags?: string[]
}

export interface TaskRunStartRequestApi {
    /** Initial or follow-up user message to include in the run prompt. */
    pending_user_message?: string
    /**
     * Identifiers for run artifacts that should be attached to the next user message delivered to the sandbox.
     * @items.maxLength 128
     */
    pending_user_artifact_ids?: string[]
}

/**
 * Response containing a JWT token (and resolved base URL) for reading a task run's live event stream
 */
export interface StreamReadTokenResponseApi {
    /** Run-scoped JWT the browser presents to the agent-proxy to read this run's live event stream */
    token: string
    /**
     * Base URL of the agent-proxy to read the stream from when routing via the proxy is enabled for this user. Null means read from the Django endpoint directly (same-origin). The client appends the run's stream path and sends the token as a Bearer header when this is set.
     * @nullable
     */
    stream_base_url: string | null
}

export interface TaskRunSubscriptionTokenRequestApi {
    /**
     * SHA-256 hex digest of the access token Codex rejected. The server refreshes only when this names its current token; otherwise it returns the newer token it already holds.
     * @nullable
     * @pattern ^[0-9a-f]{64}$
     */
    rejected_access_token_sha256?: string | null
}

export interface TaskRunSubscriptionTokenResponseApi {
    /** ChatGPT access token for the Codex app-server. It can stay valid for several days. */
    access_token: string
    /** ChatGPT account the access token belongs to */
    account_id: string
    /**
     * ChatGPT plan of the account, when known
     * @nullable
     */
    plan_type: string | null
    /** When the access token expires. Request a new one before this time. */
    expires_at: string
}

export interface TaskSessionResponseApi {
    /** Task session identifier */
    id: string
    /**
     * Temporary URL for downloading the session
     * @nullable
     */
    download_url: string | null
    /**
     * SHA-256 digest of the current session content
     * @nullable
     */
    content_sha256: string | null
}

export interface TaskSessionSyncResponseApi {
    /** Task session identifier */
    id: string
    /** SHA-256 digest of the uploaded session content */
    content_sha256: string
}

/**
 * * `slack_message` - slack_message
 * * `slack_canvas` - slack_canvas
 * * `document` - document
 * * `spreadsheet` - spreadsheet
 * * `dashboard` - dashboard
 * * `file` - file
 * * `github_pr` - github_pr
 */
export type ArtifactType2f0EnumApi = (typeof ArtifactType2f0EnumApi)[keyof typeof ArtifactType2f0EnumApi]

export const ArtifactType2f0EnumApi = {
    SlackMessage: 'slack_message',
    SlackCanvas: 'slack_canvas',
    Document: 'document',
    Spreadsheet: 'spreadsheet',
    Dashboard: 'dashboard',
    File: 'file',
    GithubPr: 'github_pr',
} as const

/**
 * * `slack_message` - slack_message
 * * `slack_canvas` - slack_canvas
 * * `slack_file` - slack_file
 * * `document_connector` - document_connector
 * * `github_pr` - github_pr
 */
export type AdapterEnumApi = (typeof AdapterEnumApi)[keyof typeof AdapterEnumApi]

export const AdapterEnumApi = {
    SlackMessage: 'slack_message',
    SlackCanvas: 'slack_canvas',
    SlackFile: 'slack_file',
    DocumentConnector: 'document_connector',
    GithubPr: 'github_pr',
} as const

/**
 * * `active` - active
 * * `failed` - failed
 */
export type TaskArtifactStatusEnumApi = (typeof TaskArtifactStatusEnumApi)[keyof typeof TaskArtifactStatusEnumApi]

export const TaskArtifactStatusEnumApi = {
    Active: 'active',
    Failed: 'failed',
} as const

export type TaskRunLivingArtifactResponseApiVersionsItem = { [key: string]: unknown }

export interface TaskRunLivingArtifactResponseApi {
    /** Stable living artifact id. Use this id when editing the artifact. */
    id: string
    /** Task id this living artifact belongs to. */
    task_id: string
    /** Task run id that created or currently owns this artifact. */
    run_id: string
    /** Project id that owns this artifact. */
    team_id: number
    /** Human-readable artifact name. */
    name: string
    /** Artifact format or delivery surface, such as document, spreadsheet, slack_canvas, file, or slack_message.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `document` - document
     * * `spreadsheet` - spreadsheet
     * * `dashboard` - dashboard
     * * `file` - file
     * * `github_pr` - github_pr */
    artifact_type: ArtifactType2f0EnumApi
    /** Adapter that currently stores or edits the artifact.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `slack_file` - slack_file
     * * `document_connector` - document_connector
     * * `github_pr` - github_pr */
    adapter: AdapterEnumApi
    /** Current registry status for the artifact.
     *
     * * `active` - active
     * * `failed` - failed */
    status: TaskArtifactStatusEnumApi
    /** Adapter-specific location, such as S3 key or Slack canvas id. */
    location: unknown
    /** Adapter-specific metadata for external storage and source tracking. */
    metadata: unknown
    /** Current version number for the artifact. */
    current_version: number
    /** Chronological version records for this artifact. */
    versions: TaskRunLivingArtifactResponseApiVersionsItem[]
    /**
     * ISO timestamp when created.
     * @nullable
     */
    created_at?: string | null
    /**
     * ISO timestamp when last updated.
     * @nullable
     */
    updated_at?: string | null
}

export interface TaskRunLivingArtifactsResponseApi {
    /** Living artifacts for this task run. */
    artifacts: TaskRunLivingArtifactResponseApi[]
}

/**
 * Optional metadata to persist with the living artifact.
 */
export type TaskRunLivingArtifactCreateRequestApiMetadata = { [key: string]: unknown }

export interface TaskRunLivingArtifactCreateRequestApi {
    /**
     * Human-readable artifact name, used as the title.
     * @maxLength 255
     */
    name: string
    /** Artifact format or delivery surface to create, such as document, spreadsheet, slack_canvas, or file.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `document` - document
     * * `spreadsheet` - spreadsheet
     * * `dashboard` - dashboard
     * * `file` - file
     * * `github_pr` - github_pr */
    artifact_type?: ArtifactType2f0EnumApi
    /** Optional preferred external storage or delivery adapter. Slack adapters deliver into the mapped Slack thread; omitted Slack-run documents use Slack canvas, omitted Slack-run files and spreadsheets use Slack file upload, and document_connector uses a connected external document provider.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `slack_file` - slack_file
     * * `document_connector` - document_connector
     * * `github_pr` - github_pr */
    adapter?: AdapterEnumApi
    /**
     * Markdown or text content for the initial artifact version.
     * @maxLength 500000
     */
    content?: string
    /** Base64-encoded binary content for Slack file uploads or other external adapters. Prefer source_artifact_id or source_storage_path for large files that were already uploaded as run output artifacts. */
    content_base64?: string
    /**
     * MIME type for content_base64 or source-backed artifacts, such as application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.
     * @maxLength 255
     */
    content_type?: string
    /** Existing run artifact id to use as the initial content source. Only agent-uploaded output artifacts are accepted; internal run artifacts are rejected. */
    source_artifact_id?: string
    /** Existing run artifact storage_path to use as the initial content source. Only agent-uploaded output artifacts are accepted; internal run artifacts are rejected. */
    source_storage_path?: string
    /** Optional metadata to persist with the living artifact. */
    metadata?: TaskRunLivingArtifactCreateRequestApiMetadata
}

export type TaskRunLivingArtifactOpenResponseApiVersionsItem = { [key: string]: unknown }

export interface TaskRunLivingArtifactOpenResponseApi {
    /** Stable living artifact id. Use this id when editing the artifact. */
    id: string
    /** Task id this living artifact belongs to. */
    task_id: string
    /** Task run id that created or currently owns this artifact. */
    run_id: string
    /** Project id that owns this artifact. */
    team_id: number
    /** Human-readable artifact name. */
    name: string
    /** Artifact format or delivery surface, such as document, spreadsheet, slack_canvas, file, or slack_message.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `document` - document
     * * `spreadsheet` - spreadsheet
     * * `dashboard` - dashboard
     * * `file` - file
     * * `github_pr` - github_pr */
    artifact_type: ArtifactType2f0EnumApi
    /** Adapter that currently stores or edits the artifact.
     *
     * * `slack_message` - slack_message
     * * `slack_canvas` - slack_canvas
     * * `slack_file` - slack_file
     * * `document_connector` - document_connector
     * * `github_pr` - github_pr */
    adapter: AdapterEnumApi
    /** Current registry status for the artifact.
     *
     * * `active` - active
     * * `failed` - failed */
    status: TaskArtifactStatusEnumApi
    /** Adapter-specific location, such as S3 key or Slack canvas id. */
    location: unknown
    /** Adapter-specific metadata for external storage and source tracking. */
    metadata: unknown
    /** Current version number for the artifact. */
    current_version: number
    /** Chronological version records for this artifact. */
    versions: TaskRunLivingArtifactOpenResponseApiVersionsItem[]
    /**
     * ISO timestamp when created.
     * @nullable
     */
    created_at?: string | null
    /**
     * ISO timestamp when last updated.
     * @nullable
     */
    updated_at?: string | null
    /**
     * Current artifact content when the adapter can read it directly.
     * @nullable
     */
    content?: string | null
}

/**
 * Optional metadata to merge into the artifact registry record.
 */
export type TaskRunLivingArtifactEditRequestApiMetadata = { [key: string]: unknown }

export interface TaskRunLivingArtifactEditRequestApi {
    /**
     * Optional new human-readable artifact name.
     * @maxLength 255
     */
    name?: string
    /**
     * Markdown or text content for the next version.
     * @maxLength 500000
     */
    content?: string
    /** Base64-encoded binary content for the next version, used by adapters such as slack_file. */
    content_base64?: string
    /**
     * MIME type for content_base64 or source-backed edits.
     * @maxLength 255
     */
    content_type?: string
    /** Existing run artifact id to use as the next version content source. Only agent-uploaded output artifacts are accepted; internal run artifacts are rejected. */
    source_artifact_id?: string
    /** Existing run artifact storage_path to use as the next version content source. Only agent-uploaded output artifacts are accepted; internal run artifacts are rejected. */
    source_storage_path?: string
    /** Optional metadata to merge into the artifact registry record. */
    metadata?: TaskRunLivingArtifactEditRequestApiMetadata
}

/**
 * Insight query JSON to render ad hoc, e.g. {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", ...}}. SQL queries (DataVisualizationNode, HogQLQuery) are not supported yet. Provide exactly one of query or insight_id.
 */
export type TaskRunLivingArtifactChartRequestApiQuery = { [key: string]: unknown }

export interface TaskRunLivingArtifactChartRequestApi {
    /**
     * Chart title, also used as the delivered file name.
     * @maxLength 255
     */
    name: string
    /** Insight query JSON to render ad hoc, e.g. {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", ...}}. SQL queries (DataVisualizationNode, HogQLQuery) are not supported yet. Provide exactly one of query or insight_id. */
    query?: TaskRunLivingArtifactChartRequestApiQuery
    /** Numeric id of a saved insight to render. Provide exactly one of query or insight_id. */
    insight_id?: number
}

export interface TaskRunLivingArtifactChartResponseApi {
    /** The living artifact registered for delivery. */
    artifact: TaskRunLivingArtifactResponseApi
    /** Id of the rendered PNG export backing the chart. */
    export_asset_id: number
    /**
     * Link to explore this chart interactively in PostHog.
     * @nullable
     */
    url?: string | null
}

export type TaskThreadMessageDTOApiPayload = { [key: string]: unknown }

/**
 * Response shape for one message in a task's thread.
 */
export interface TaskThreadMessageDTOApi {
    id: string
    task: string
    author_kind: string
    event: string
    payload: TaskThreadMessageDTOApiPayload
    content: string
    created_at: string
    author?: TaskUserBasicInfoApi | null
    /** @nullable */
    forwarded_to_agent_at?: string | null
    forwarded_by?: TaskUserBasicInfoApi | null
}

export interface PaginatedTaskThreadMessageDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TaskThreadMessageDTOApi[]
}

/**
 * Request body for posting a thread message.
 */
export interface TaskThreadMessageWriteApi {
    /** Message text. */
    content: string
}

/**
 * The default AI run selection stored at team or user level.
 *
 * Write payload for the tasks config endpoints and the `ai_run_preferences` block of
 * their responses. What a complete selection is depends on the harness: an ACP default
 * sets `runtime_adapter` and `model` together, a Pi default sets `model` alone. Send
 * every field as null to clear a stored preference.
 */
export interface TasksAIRunPreferencesApi {
    /** Harness the default runs on: 'acp' for the Claude and Codex adapters, 'pi' for the Pi harness. Defaults to 'acp' when omitted.
     *
     * * `acp` - ACP
     * * `pi` - Pi */
    runtime?: TaskRuntimeEnumApi | null
    /** Default agent runtime adapter for new task runs. Use 'claude' for the Claude runtime or 'codex' for the Codex runtime. Must be set together with `model`, and must be null when `runtime` is 'pi'.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /**
     * Default LLM model identifier for new task runs. Must be set together with `runtime_adapter` on the ACP harness, and is required on its own for a Pi default.
     * @nullable
     */
    model?: string | null
    /** Default reasoning effort for models that expose an effort control. A Pi default stores a Pi thinking level here, which also allows 'off' and 'minimal'.
     *
     * * `off` - off
     * * `minimal` - minimal
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: TaskRunReasoningEffortEnumApi | null
}

/**
 * * `user` - user
 * * `team` - team
 * * `none` - none
 */
export type TasksResolvedAIRunDefaultsSourceEnumApi =
    (typeof TasksResolvedAIRunDefaultsSourceEnumApi)[keyof typeof TasksResolvedAIRunDefaultsSourceEnumApi]

export const TasksResolvedAIRunDefaultsSourceEnumApi = {
    User: 'user',
    Team: 'team',
    None: 'none',
} as const

/**
 * The AI run selection a new run will effectively use when the caller pins nothing,
 * plus which preference level supplied it.
 */
export interface TasksResolvedAIRunDefaultsApi {
    /** Harness the effective default runs on: 'acp' or 'pi'. 'acp' when no preference is stored. */
    runtime: string
    /**
     * Effective default runtime adapter, or null when no preference is stored or the harness is Pi.
     * @nullable
     */
    runtime_adapter: string | null
    /**
     * Effective default model identifier, or null when no preference is stored.
     * @nullable
     */
    model: string | null
    /**
     * Effective default reasoning effort, or null when unset or unsupported.
     * @nullable
     */
    reasoning_effort: string | null
    /** Preference level that supplied the default: the caller's own per-project preference ('user'), the project default ('team'), or 'none'.
     *
     * * `user` - user
     * * `team` - team
     * * `none` - none */
    source: TasksResolvedAIRunDefaultsSourceEnumApi
}

/**
 * The requesting user's per-project task defaults, shared by PostHog Desktop and the web app.
 */
export interface TasksTaskDefaultsApi {
    /**
     * When true, new tasks start in plan mode: the agent makes a plan and waits for approval. Null when you never set it.
     * @nullable
     */
    start_in_plan_mode: boolean | null
    /**
     * When true, a cloud run that changes code always opens a draft pull request. Null when you never set it.
     * @nullable
     */
    auto_publish_cloud_runs: boolean | null
    /**
     * The cloud target new tasks start on, as `environment:<sandbox environment id>` or `image:<custom image id>`. Null means the default sandbox. Clients fall back to the default sandbox when the target no longer exists.
     * @nullable
     * @pattern ^(environment|image):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$
     */
    default_cloud_target: string | null
}

/**
 * The requesting user's per-project tasks configuration.
 */
export interface TasksUserConfigResponseApi {
    /** The requesting user's per-project default AI run triple; all fields null when unset. */
    ai_run_preferences: TasksAIRunPreferencesApi
    /** The defaults a new run will use when no explicit runtime selection is sent. */
    resolved_ai_run_defaults: TasksResolvedAIRunDefaultsApi
    /** Your personal instructions, which PostHog cloud agents read in Tasks runs you start, after the project instructions. Anyone who continues a task you started can see them. Empty when unset. */
    agent_instructions: string
    /** Your per-project defaults for new tasks. Unset defaults are false. */
    task_defaults: TasksTaskDefaultsApi
}

/**
 * Markdown instructions that PostHog cloud agents load as their user-level AGENTS.md in Tasks runs.
 */
export interface TasksAgentInstructionsApi {
    /**
     * Markdown instructions that PostHog cloud agents read in every eligible Tasks run, the same way a local agent reads AGENTS.md. Send an empty string to clear.
     * @maxLength 20000
     */
    agent_instructions: string
}

/**
 * A partial update of the requesting user's task defaults. Fields left out keep their stored value.
 */
export interface TasksTaskDefaultsUpdateApi {
    /** When true, new tasks start in plan mode: the agent makes a plan and waits for approval. Null when you never set it. */
    start_in_plan_mode?: boolean
    /** When true, a cloud run that changes code always opens a draft pull request. Null when you never set it. */
    auto_publish_cloud_runs?: boolean
    /**
     * The cloud target new tasks start on, as `environment:<sandbox environment id>` or `image:<custom image id>`. Null means the default sandbox. Clients fall back to the default sandbox when the target no longer exists.
     * @nullable
     * @pattern ^(environment|image):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$
     */
    default_cloud_target?: string | null
}

/**
 * The team's active onboarding wizard cloud run, used to rehydrate
 * the setup-progress FAB when the run was started server-side (drop flow).
 */
export interface WizardCloudRunDTOApi {
    /** Id of the onboarding wizard task. */
    task_id: string
    /** Id of the task's latest run, for reconnecting to its progress stream. */
    run_id: string
    /** Latest run status (e.g. queued, in_progress, completed, failed). */
    status: string
    /**
     * When the run was created, for the FAB's elapsed timer.
     * @nullable
     */
    started_at?: string | null
}

/**
 * Team-level tasks configuration.
 */
export interface TasksTeamConfigResponseApi {
    /** Project-wide default AI run triple; all fields null when unset. */
    ai_run_preferences: TasksAIRunPreferencesApi
    /** Project instructions that PostHog cloud agents read in every eligible Tasks run, including autonomous runs such as scouts and loops. Empty when unset. */
    agent_instructions: string
}

/**
 * One model a run may use. Reads a `ModelChoice` straight off the catalogue facade.
 *
 * Both enums are declared with the same choices the run-detail response uses, so clients get the
 * generated adapter/effort types here rather than bare strings.
 */
export interface ModelChoiceApi {
    /** Runtime that drives this model, such as 'claude' or 'codex'.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter: RuntimeAdapterEnumApi
    model: string
    /** Display name for the model, such as 'Claude Opus 4.8'. */
    display_name: string
    /** Reasoning efforts this model accepts, in ascending order. Empty for a model with no effort control. */
    supported_efforts: ReasoningEffortEnumApi[]
    /**
     * Per-token cost against the catalogue baseline, ready to display, such as '2.5x' or '~0.55x'. Prefixed when the input and output rates diverge enough that one number flatters either. Null for a model the catalogue quotes no rate for.
     * @nullable
     */
    cost_multiplier?: string | null
    /**
     * The list rates behind the multiplier, ready to display, such as 'Input $2 · Output $10 per 1M tokens'. Null wherever cost_multiplier is null.
     * @nullable
     */
    cost_summary?: string | null
    /** Whether a picker should offer this model. False for an older version a run may still use, which is listed only when include_unoffered is set. */
    offered: boolean
    /** Largest context window the model accepts, in tokens. */
    context_window?: number
    /** Whether the project's plan may run this model. A free plan may run only the free-tier models. */
    allowed?: boolean
}

export interface ModelCatalogueResponseApi {
    /** Every model a run may use, newest catalogue from the LLM gateway. Empty when the gateway is unreachable. */
    models: ModelChoiceApi[]
    /** Display name of the model every cost_multiplier is measured against, such as 'Claude Sonnet 5'. */
    cost_baseline: string
}

export interface PinnedTaskIdsResponseApi {
    /** Visible task IDs pinned by the requester, newest pin first. */
    task_ids: string[]
}

export interface TaskPullRequestTitlesRequestApi {
    /**
     * Task IDs whose latest run's pull request titles to fetch (max 30).
     * @maxItems 30
     */
    ids: string[]
}

/**
 * Pull request titles keyed by normalized GitHub URL. A pull request is missing when GitHub could not return its title.
 */
export type TaskPullRequestTitlesApiTitles = { [key: string]: string }

export interface TaskPullRequestTitlesApi {
    /** Pull request titles keyed by normalized GitHub URL. A pull request is missing when GitHub could not return its title. */
    titles: TaskPullRequestTitlesApiTitles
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

export interface RepoRoutingRuleApi {
    readonly id: string
    /**
     * Plain-text description of the requests that should route to the repository, e.g. 'anything about the internal dashboard'. At most 300 characters.
     * @maxLength 300
     */
    rule_text: string
    /**
     * Target repository as owner/repo, e.g. 'posthog/posthog.com'.
     * @maxLength 255
     */
    repository: string
    readonly priority: number
    /** Who created the rule, from the UI or the Slack commands. Null when that user was deleted. */
    readonly created_by: UserBasicApi | null
    readonly created_at: string
    readonly updated_at: string
}

export interface PatchedRepoRoutingRuleApi {
    readonly id?: string
    /**
     * Plain-text description of the requests that should route to the repository, e.g. 'anything about the internal dashboard'. At most 300 characters.
     * @maxLength 300
     */
    rule_text?: string
    /**
     * Target repository as owner/repo, e.g. 'posthog/posthog.com'.
     * @maxLength 255
     */
    repository?: string
    readonly priority?: number
    /** Who created the rule, from the UI or the Slack commands. Null when that user was deleted. */
    readonly created_by?: UserBasicApi | null
    readonly created_at?: string
    readonly updated_at?: string
}

export interface TaskRepositoriesResponseApi {
    /** Distinct repositories in use by non-deleted, non-internal tasks for the current team. */
    repositories: string[]
}

/**
 * * `needs_setup` - needs_setup
 * * `detected` - detected
 * * `waiting_for_data` - waiting_for_data
 * * `ready` - ready
 * * `not_applicable` - not_applicable
 * * `unknown` - unknown
 */
export type CapabilityStateStateEnumApi = (typeof CapabilityStateStateEnumApi)[keyof typeof CapabilityStateStateEnumApi]

export const CapabilityStateStateEnumApi = {
    NeedsSetup: 'needs_setup',
    Detected: 'detected',
    WaitingForData: 'waiting_for_data',
    Ready: 'ready',
    NotApplicable: 'not_applicable',
    Unknown: 'unknown',
} as const

/**
 * Supporting evidence
 */
export type CapabilityStateApiEvidence = { [key: string]: unknown }

export interface CapabilityStateApi {
    /** Current state of the capability
     *
     * * `needs_setup` - needs_setup
     * * `detected` - detected
     * * `waiting_for_data` - waiting_for_data
     * * `ready` - ready
     * * `not_applicable` - not_applicable
     * * `unknown` - unknown */
    state: CapabilityStateStateEnumApi
    /** Whether the state is estimated from static analysis */
    estimated: boolean
    /** Human-readable explanation */
    reason: string
    /** Supporting evidence */
    evidence?: CapabilityStateApiEvidence
}

export interface ScanEvidenceApi {
    /** Number of files scanned */
    filesScanned: number
    /** Total candidate files detected */
    detectedFilesCount: number
    /** Number of distinct event names found */
    eventNameCount: number
    /** Whether posthog.init() was found in scanned files */
    foundPosthogInit: boolean
    /** Whether posthog.capture() was found in scanned files */
    foundPosthogCapture: boolean
    /** Whether error tracking signals were found in scanned files */
    foundErrorSignal: boolean
}

export interface RepositoryReadinessResponseApi {
    /** Normalized repository identifier */
    repository: string
    /** Repository classification */
    classification: string
    /** Whether the repository is excluded from readiness checks */
    excluded: boolean
    /** Tracking capability state */
    coreSuggestions: CapabilityStateApi
    /** Computer vision capability state */
    replayInsights: CapabilityStateApi
    /** Error tracking capability state */
    errorInsights: CapabilityStateApi
    /** Overall readiness state */
    overall: string
    /** Count of replay-derived evidence tasks */
    evidenceTaskCount: number
    /** Lookback window in days */
    windowDays: number
    /** ISO timestamp when the response was generated */
    generatedAt: string
    /** Age of cached response in seconds */
    cacheAgeSeconds: number
    /** Scan evidence details */
    scan?: ScanEvidenceApi
}

/**
 * * `task` - task
 * * `pull_request` - pull_request
 * * `artifact` - artifact
 * * `channel` - channel
 * * `canvas` - canvas
 */
export type TaskSearchResultKindEnumApi = (typeof TaskSearchResultKindEnumApi)[keyof typeof TaskSearchResultKindEnumApi]

export const TaskSearchResultKindEnumApi = {
    Task: 'task',
    PullRequest: 'pull_request',
    Artifact: 'artifact',
    Channel: 'channel',
    Canvas: 'canvas',
} as const

/**
 * * `not_started` - Not Started
 * * `queued` - Queued
 * * `in_progress` - In Progress
 * * `completed` - Completed
 * * `failed` - Failed
 * * `cancelled` - Cancelled
 */
export type TaskRunStatusEnumApi = (typeof TaskRunStatusEnumApi)[keyof typeof TaskRunStatusEnumApi]

export const TaskRunStatusEnumApi = {
    NotStarted: 'not_started',
    Queued: 'queued',
    InProgress: 'in_progress',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

/**
 * * `local` - Local
 * * `cloud` - Cloud
 */
export type TaskRunEnvironmentEnumApi = (typeof TaskRunEnvironmentEnumApi)[keyof typeof TaskRunEnvironmentEnumApi]

export const TaskRunEnvironmentEnumApi = {
    Local: 'local',
    Cloud: 'cloud',
} as const

/**
 * * `open` - open
 * * `draft` - draft
 * * `merged` - merged
 * * `closed` - closed
 * * `unknown` - unknown
 */
export type PrStateEnumApi = (typeof PrStateEnumApi)[keyof typeof PrStateEnumApi]

export const PrStateEnumApi = {
    Open: 'open',
    Draft: 'draft',
    Merged: 'merged',
    Closed: 'closed',
    Unknown: 'unknown',
} as const

export interface TaskRunSummaryApi {
    /** ID of the latest run. */
    id: string
    status: TaskRunStatusEnumApi | null
    environment: TaskRunEnvironmentEnumApi | null
    /** Execution mode of the latest run.
     *
     * * `interactive` - interactive
     * * `background` - background */
    mode: TaskExecutionModeEnumApi
    /**
     * URL of the pull request the latest run opened, or null when it opened none.
     * @nullable
     */
    pr_url: string | null
    /** State of that pull request: open, draft, merged, closed, or unknown. Null when the latest run opened no pull request.
     *
     * * `open` - open
     * * `draft` - draft
     * * `merged` - merged
     * * `closed` - closed
     * * `unknown` - unknown */
    pr_state: PrStateEnumApi | null
    /**
     * Latest summary for this task, including a summary inherited from an earlier run.
     * @nullable
     */
    task_summary?: string | null
}

export interface TaskSearchResultApi {
    /** Search document identifier. */
    id: string
    /** Type of matched resource.
     *
     * * `task` - task
     * * `pull_request` - pull_request
     * * `artifact` - artifact
     * * `channel` - channel
     * * `canvas` - canvas */
    kind: TaskSearchResultKindEnumApi
    /** Primary result label. */
    title: string
    /** Secondary result context. */
    subtitle: string
    /**
     * Containing task identifier, when applicable.
     * @nullable
     */
    task_id: string | null
    /**
     * Containing task run identifier, when applicable.
     * @nullable
     */
    task_run_id: string | null
    /**
     * Containing space identifier, when applicable.
     * @nullable
     */
    channel_id: string | null
    /** Who created the containing task, when the match has one. */
    created_by: TaskUserBasicInfoApi | null
    /**
     * What created the containing task, for example 'slack'.
     * @nullable
     */
    origin_product: string | null
    /** Status of the containing task's most recent run. */
    latest_run: TaskRunSummaryApi | null
    /** When the matched resource last changed. */
    updated_at: string
    /** Resource-specific navigation metadata. */
    metadata: unknown
}

/**
 * Slack-side identifiers and the mapping metadata for a thread → task lookup.
 */
export interface SlackThreadContextThreadApi {
    /** Echoed input URL. */
    url: string
    /** Slack channel id parsed from the URL (e.g. C0ACRAMJUAG). */
    channel: string
    /** Slack thread_ts (e.g. 1779956938.619299). */
    thread_ts: string
    /**
     * Slack workspace id (e.g. T…). Null when no mapping exists yet.
     * @nullable
     */
    slack_workspace_id: string | null
    /**
     * The Slack user who triggered the task. Null when no mapping exists yet.
     * @nullable
     */
    mentioning_slack_user_id: string | null
    /**
     * Temporal workflow id of the per-conversation mention queue (`slack-app-mention-<workspace>:<channel>:<thread_ts>`) that serializes the thread's messages before any run exists. Null when the workspace id cannot be resolved.
     * @nullable
     */
    queue_workflow_id: string | null
    /**
     * Full Temporal Web UI URL for the mention queue workflow; null when `TEMPORAL_UI_HOST` is unset.
     * @nullable
     */
    queue_workflow_url: string | null
    /**
     * Absolute URL to the SlackThreadTaskMapping row in Django admin. Null when no mapping exists.
     * @nullable
     */
    mapping_admin_url: string | null
}

/**
 * The PostHog Task linked to the Slack thread.
 */
export interface SlackThreadContextTaskApi {
    /** UUID of the Task row. */
    id: string
    /** Team that owns the task. */
    team_id: number
    /** Task title (typically the first ~255 chars of the Slack ask). */
    title: string
    /**
     * Resolved repository in `org/repo` form, or null if the run started without a repo.
     * @nullable
     */
    repository: string | null
    /** `Task.OriginProduct` (`slack` for slack-originated tasks). */
    origin_product: string
    /** When the task was created (server-side timestamp). */
    created_at: string
    /** Absolute URL to the task detail page in the PostHog app. */
    url: string
    /** Absolute URL to the Task row in Django admin. */
    admin_url: string
}

/**
 * The internal sandbox run the discovery agent used to pick this run's repo.
 *
 * Only present when the originating mention was ambiguous (multiple candidate
 * repos, no explicit mention) — that's the only path that spins up a research
 * sandbox. Null otherwise.
 */
export interface SlackThreadContextRepoResearchApi {
    /** UUID of the internal repo-research Task. */
    task_id: string
    /** UUID of the internal repo-research TaskRun. */
    run_id: string
    /**
     * Research run status, or null if the run row could not be loaded.
     * @nullable
     */
    status: string | null
    /** Temporal workflow id for the research sandbox run (`task-processing-<task_id>-<run_id>`, or a caller-prefixed variant). */
    task_processing_workflow_id: string
    /**
     * Full Temporal Web UI URL for the research workflow; null when `TEMPORAL_UI_HOST` is unset.
     * @nullable
     */
    task_processing_workflow_url: string | null
    /**
     * Live sandbox tunnel URL for the research run, when one was attached.
     * @nullable
     */
    sandbox_url: string | null
    /** Absolute URL to the research task detail page (carries `?ph_debug=true`). */
    task_view_url: string
    /**
     * Absolute URL to the run log API for the research run, which returns its JSONL log transcript. Null when the research run row is gone.
     * @nullable
     */
    log_entries_url: string | null
}

/**
 * One TaskRun and its associated Temporal workflow handles.
 */
export interface SlackThreadContextRunApi {
    /** UUID of the TaskRun row. */
    id: string
    /** Run status (queued/in_progress/completed/failed/…). */
    status: string
    /** When the run was created. */
    created_at: string
    /**
     * When the run reached a terminal state, or null while still running.
     * @nullable
     */
    completed_at: string | null
    /**
     * Live sandbox tunnel URL, when one was attached.
     * @nullable
     */
    sandbox_url: string | null
    /**
     * PR URL produced by the run, when one was opened.
     * @nullable
     */
    pr_url: string | null
    /**
     * Error captured on terminal failure, or null on success.
     * @nullable
     */
    error_message: string | null
    /** Temporal workflow id for the sandbox/agent run (`task-processing-<task_id>-<run_id>`, or a caller-prefixed variant). */
    task_processing_workflow_id: string
    /**
     * Full Temporal Web UI URL for the task-processing workflow; null when `TEMPORAL_UI_HOST` is unset.
     * @nullable
     */
    task_processing_workflow_url: string | null
    /**
     * Temporal workflow id of the Slack mention that dispatched this run (`slack-app-mention-processing-<workspace>:<event_id_or_channel:ts>`). Null for runs created before this field was persisted.
     * @nullable
     */
    mention_workflow_id: string | null
    /**
     * Full Temporal Web UI URL for the mention dispatch workflow; null when unavailable.
     * @nullable
     */
    mention_workflow_url: string | null
    /** Absolute URL to the task detail page focused on this run. */
    task_view_url: string
    /** Absolute URL to the run log API for this run. It returns the run's JSONL log transcript, preceded by the logs of any runs it resumed from. */
    log_entries_url: string
    /** The discovery-agent sandbox that picked this run's repo, when the mention was ambiguous. */
    repo_research: SlackThreadContextRepoResearchApi | null
    /** Absolute URL to the TaskRun row in Django admin (includes a log download action). */
    admin_url: string
}

/**
 * Top-level response for the slack-thread debug endpoint.
 */
export interface SlackThreadContextResponseApi {
    /** Slack-side identifiers and the mapping metadata. */
    thread: SlackThreadContextThreadApi
    /** Linked PostHog Task. Null when no mapping was found for the thread. */
    task: SlackThreadContextTaskApi | null
    /** All runs on the task, oldest first. Empty when no mapping was found. */
    runs: SlackThreadContextRunApi[]
}

/**
 * * `autoresearch` - autoresearch
 * * `context_layer` - context_layer
 * * `error_tracking` - error_tracking
 * * `eval_clusters` - eval_clusters
 * * `experiments` - experiments
 * * `feature_flags` - feature_flags
 * * `hogdesk` - hogdesk
 * * `image_builder` - image_builder
 * * `knowledge_writer` - knowledge_writer
 * * `loop` - loop
 * * `mcp_analytics` - mcp_analytics
 * * `onboarding` - onboarding
 * * `posthog_ai` - posthog_ai
 * * `posthog_desktop` - posthog_desktop
 * * `posthog_mobile` - posthog_mobile
 * * `posthog_web` - posthog_web
 * * `review_hog` - review_hog
 * * `scout_suggestions` - scout_suggestions
 * * `session_summaries` - session_summaries
 * * `signal_report` - signal_report
 * * `signals_chat` - signals_chat
 * * `signals_scout` - signals_scout
 * * `slack` - slack
 * * `space_setup` - space_setup
 * * `support_queue` - support_queue
 * * `support_reply` - support_reply
 * * `task_analysis` - task_analysis
 * * `workflow` - workflow
 */
export type TaskListSourceEnumApi = (typeof TaskListSourceEnumApi)[keyof typeof TaskListSourceEnumApi]

export const TaskListSourceEnumApi = {
    Autoresearch: 'autoresearch',
    ContextLayer: 'context_layer',
    ErrorTracking: 'error_tracking',
    EvalClusters: 'eval_clusters',
    Experiments: 'experiments',
    FeatureFlags: 'feature_flags',
    Hogdesk: 'hogdesk',
    ImageBuilder: 'image_builder',
    KnowledgeWriter: 'knowledge_writer',
    Loop: 'loop',
    McpAnalytics: 'mcp_analytics',
    Onboarding: 'onboarding',
    PosthogAi: 'posthog_ai',
    PosthogDesktop: 'posthog_desktop',
    PosthogMobile: 'posthog_mobile',
    PosthogWeb: 'posthog_web',
    ReviewHog: 'review_hog',
    ScoutSuggestions: 'scout_suggestions',
    SessionSummaries: 'session_summaries',
    SignalReport: 'signal_report',
    SignalsChat: 'signals_chat',
    SignalsScout: 'signals_scout',
    Slack: 'slack',
    SpaceSetup: 'space_setup',
    SupportQueue: 'support_queue',
    SupportReply: 'support_reply',
    TaskAnalysis: 'task_analysis',
    Workflow: 'workflow',
} as const

export interface TaskSourcesResponseApi {
    /** Distinct sources of the requester's own non-archived tasks, sorted, in the words of the task list `sources` filter. Each value filters the task list back to at least one task. */
    sources: TaskListSourceEnumApi[]
}

export interface TaskSummariesRequestApi {
    /**
     * Task IDs to fetch summaries for (max 5000). Response is paginated; follow the `next` cursor to retrieve all results.
     * @maxItems 5000
     */
    ids: string[]
}

/**
 * Summary response for a task — reads from a frozen ``TaskSummaryDTO``.
 */
export interface TaskSummaryDTOApi {
    id: string
    title: string
    /** @nullable */
    repository: string | null
    /**
     * ID of the user who created the task, or null for system-created tasks.
     * @nullable
     */
    created_by_id: number | null
    created_at: string
    updated_at: string
    origin_product?: string
    latest_run?: TaskRunSummaryApi | null
    /** Where the task is now: queued, running, idle or done. Null on older tasks not filled in yet.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done */
    status?: TaskStatusEnumApi | null
    /** Why the task stopped. Set only when `status` is `idle` or `done`.
     *
     * * `turn_closed` - Turn closed
     * * `user_stopped` - User stopped
     * * `provision_failed` - Provision failed
     * * `unexpected_failure` - Unexpected failure
     * * `timed_out` - Timed out
     * * `budget_spent` - Budget spent
     * * `credit_spent` - Credit spent
     * * `access_changed` - Access changed
     * * `finished` - Finished
     * * `closed` - Closed
     * * `cancelled` - Cancelled */
    status_reason?: TaskStatusReasonEnumApi | null
}

export interface PaginatedTaskSummaryDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TaskSummaryDTOApi[]
}

/**
 * * `user_created` - user_created
 * * `posthog_ai` - posthog_ai
 * * `signal_report` - signal_report
 */
export type WarmTaskRequestOriginProductEnumApi =
    (typeof WarmTaskRequestOriginProductEnumApi)[keyof typeof WarmTaskRequestOriginProductEnumApi]

export const WarmTaskRequestOriginProductEnumApi = {
    UserCreated: 'user_created',
    PosthogAi: 'posthog_ai',
    SignalReport: 'signal_report',
} as const

/**
 * Request body for warming a full idling Run while composing a Code-app cloud task.
 *
 * Collection-level: no task exists yet at typing time. The warmer births a draft Task and an
 * interactive Run that boots and starts the agent, optionally cloning and checking out a repository,
 * then idles awaiting the first message. `github_integration` is a plain integration PK (an integer);
 * the view re-scopes it to the caller's team before use.
 */
export interface WarmTaskRequestApi {
    /**
     * Optional GitHub repository to clone, in `organization/repo` format (e.g. `posthog/posthog`).
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
    /**
     * GitHub repositories to clone into the warm sandbox, each in `organization/repo` format.
     * @maxItems 3
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Primary key of the team's GitHub integration. Required when a repository is selected (it is what the sandbox clones with). Accepted without a repository too: the warm Run then boots with that integration's GitHub credentials, matching a repo-less create that carries it.
     * @nullable
     */
    github_integration?: number | null
    /**
     * Branch to check out in the warm sandbox. Defaults to the repository's default branch when omitted.
     * @maxLength 255
     * @nullable
     */
    branch?: string | null
    /** Agent runtime adapter to warm the sandbox on ('claude' or 'codex'). The warm Run starts the agent on this runtime so a matching submit reuses it; a submit selecting a different runtime falls through to a cold Run instead of reusing a mismatched warm session.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter?: RuntimeAdapterEnumApi | null
    /**
     * LLM model identifier to warm the sandbox on. A submit selecting a different model won't reuse this warm Run.
     * @nullable
     */
    model?: string | null
    /** Reasoning effort to warm the sandbox on for models that expose an effort control.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high
     * * `xhigh` - xhigh
     * * `max` - max
     * * `ultracode` - ultracode */
    reasoning_effort?: ReasoningEffortEnumApi | null
    /**
     * Optional sandbox environment to provision before the task is submitted.
     * @nullable
     */
    sandbox_environment_id?: string | null
    /**
     * Optional custom base image to provision before the task is submitted; takes precedence over the environment's image.
     * @nullable
     */
    custom_image_id?: string | null
    /** Product the warm Run is for. Fixed when the sandbox boots — it selects the OAuth app, the quota gate, the warm-pool budget, and PR authorship — so a submit only reuses a warm born under the same origin. Defaults to the Code app.
     *
     * * `user_created` - user_created
     * * `posthog_ai` - posthog_ai
     * * `signal_report` - signal_report */
    origin_product?: WarmTaskRequestOriginProductEnumApi
    /** Permission mode to boot the agent session on. Read at session construction, so it cannot be changed once the sandbox is warm — a submit selecting a different mode falls through to a cold Run. Omit to take the runtime's default.
     *
     * * `default` - default
     * * `acceptEdits` - acceptEdits
     * * `plan` - plan
     * * `bypassPermissions` - bypassPermissions
     * * `auto` - auto
     * * `read-only` - read-only
     * * `full-access` - full-access */
    initial_permission_mode?: TaskRunBootstrapCreateRequestInitialPermissionModeEnumApi | null
    /**
     * Inbox report the warm discussion is about. Required with origin_product `signal_report`, where the warm Run boots repo-less and the submit that creates the report's discussion task activates it.
     * @nullable
     */
    signal_report?: string | null
}

/**
 * Response for a successful warm request — the draft Task + idling warm Run reused on submit.
 */
export interface WarmTaskResponseApi {
    /** Id of the draft Task birthed for the warm Run. */
    task_id: string
    /** Id of the idling warm Run. The normal create+run path reuses and activates it on submit. */
    run_id: string
    /** The server can negotiate the final permission mode before activating an explicitly targeted warm run. */
    permission_mode_mutable?: boolean
}

export type SandboxCustomImagesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * The list is empty when tasks from this origin product cannot run on custom images. Leave it out to list every image you can see.
     *
     * * `onboarding` - Onboarding
     * * `account_audit` - Account audit
     * * `error_tracking` - Error Tracking
     * * `eval_clusters` - Eval Clusters
     * * `user_created` - User Created
     * * `slack` - Slack
     * * `support_queue` - Support Queue
     * * `session_summaries` - Session Summaries
     * * `posthog_ai` - PostHog AI
     * * `experiments` - Experiments
     * * `signal_report` - Signal Report
     * * `autoresearch` - Autoresearch
     * * `signals_scout` - Signals Scout
     * * `scout_suggestions` - Signals Scout Suggestions
     * * `support_reply` - Support Reply
     * * `hogdesk` - HogDesk
     * * `review_hog` - ReviewHog
     * * `image_builder` - Image Builder
     * * `loop` - Loop
     * * `mcp_analytics` - MCP Analytics
     * * `signals_chat` - Signals Chat
     * * `task_analysis` - Task Analysis
     * * `workflow` - Workflow
     * * `space_setup` - Space Setup
     * * `business_knowledge` - Business Knowledge
     * * `metrics_import` - Metrics Import
     * * `knowledge_writer` - Knowledge Writer
     * * `context_layer` - Context Layer
     * * `feature_flags` - Feature Flags
     * @minLength 1
     */
    origin_product?: SandboxCustomImagesListOriginProduct
}

export type SandboxCustomImagesListOriginProduct =
    (typeof SandboxCustomImagesListOriginProduct)[keyof typeof SandboxCustomImagesListOriginProduct]

export const SandboxCustomImagesListOriginProduct = {
    Onboarding: 'onboarding',
    AccountAudit: 'account_audit',
    ErrorTracking: 'error_tracking',
    EvalClusters: 'eval_clusters',
    UserCreated: 'user_created',
    Slack: 'slack',
    SupportQueue: 'support_queue',
    SessionSummaries: 'session_summaries',
    PosthogAi: 'posthog_ai',
    Experiments: 'experiments',
    SignalReport: 'signal_report',
    Autoresearch: 'autoresearch',
    SignalsScout: 'signals_scout',
    ScoutSuggestions: 'scout_suggestions',
    SupportReply: 'support_reply',
    Hogdesk: 'hogdesk',
    ReviewHog: 'review_hog',
    ImageBuilder: 'image_builder',
    Loop: 'loop',
    McpAnalytics: 'mcp_analytics',
    SignalsChat: 'signals_chat',
    TaskAnalysis: 'task_analysis',
    Workflow: 'workflow',
    SpaceSetup: 'space_setup',
    BusinessKnowledge: 'business_knowledge',
    MetricsImport: 'metrics_import',
    KnowledgeWriter: 'knowledge_writer',
    ContextLayer: 'context_layer',
    FeatureFlags: 'feature_flags',
} as const

export type SandboxListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TaskActivityListParams = {
    /**
     * Activity timestamp from the final row of the previous page.
     */
    before?: string
    /**
     * Activity ID from the final row of the previous page.
     */
    before_id?: string
    /**
     * Maximum number of tasks to return (most recent activity first).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
}

export type TaskChannelsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TaskChannelsFeedListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TaskMentionsListParams = {
    /**
     * Maximum number of mentions to return (newest first).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only return mentions created after this ISO 8601 timestamp.
     */
    since?: string
}

export type TasksListParams = {
    /**
     * Local development only. With ph_debug=true, list all project tasks for debugging. Ignored outside local development.
     */
    all_team_tasks?: boolean
    /**
     * Filter by archived state. Defaults to excluding archived tasks. Use 'true' to list only archived tasks, 'false' for the default, or 'all' to include both.
     *
     * * `true` - true
     * * `false` - false
     * * `all` - all
     * @minLength 1
     */
    archived?: TasksListArchived
    /**
     * With true, return basic list rows for summary surfaces: each row omits the full description and includes description_preview, its first 1000 characters. Defaults to false, which returns full task rows with description. The search parameter still matches description text server-side.
     */
    basic?: boolean
    /**
     * Filter tasks to a channel's feed.
     */
    channel?: string
    /**
     * Filter tasks by the CI check rollup on their most recent run's pull request, as last observed from GitHub. 'none' means the PR has no checks.
     *
     * * `passing` - passing
     * * `failing` - failing
     * * `pending` - pending
     * * `none` - none
     * @minLength 1
     */
    ci_status?: TasksListCiStatus
    /**
     * Filter by the client that created the task
     *
     * * `posthog_desktop` - PostHog Desktop
     * * `posthog_mobile` - PostHog Mobile
     * * `posthog_web` - PostHog Web
     * @minLength 1
     */
    client_provenance?: TasksListClientProvenance
    /**
     * Filter to tasks carrying a thread comment written by this user ID.
     */
    commented_by?: number
    /**
     * Filter by creator user ID
     */
    created_by?: number
    /**
     * Exclude tasks with this origin product from the results
     *
     * * `onboarding` - Onboarding
     * * `account_audit` - Account audit
     * * `error_tracking` - Error Tracking
     * * `eval_clusters` - Eval Clusters
     * * `user_created` - User Created
     * * `slack` - Slack
     * * `support_queue` - Support Queue
     * * `session_summaries` - Session Summaries
     * * `posthog_ai` - PostHog AI
     * * `experiments` - Experiments
     * * `signal_report` - Signal Report
     * * `autoresearch` - Autoresearch
     * * `signals_scout` - Signals Scout
     * * `scout_suggestions` - Signals Scout Suggestions
     * * `support_reply` - Support Reply
     * * `hogdesk` - HogDesk
     * * `review_hog` - ReviewHog
     * * `image_builder` - Image Builder
     * * `loop` - Loop
     * * `mcp_analytics` - MCP Analytics
     * * `signals_chat` - Signals Chat
     * * `task_analysis` - Task Analysis
     * * `workflow` - Workflow
     * * `space_setup` - Space Setup
     * * `business_knowledge` - Business Knowledge
     * * `metrics_import` - Metrics Import
     * * `knowledge_writer` - Knowledge Writer
     * * `context_layer` - Context Layer
     * * `feature_flags` - Feature Flags
     * @minLength 1
     */
    exclude_origin_product?: TasksListExcludeOriginProduct
    /**
     * Filter tasks to the runs spawned by this workflow's 'Create AI task' action.
     */
    hog_flow_id?: string
    /**
     * Filter by the internal flag, which controls whether a task is shown by default, not whether it is accessible. Defaults to excluding internal tasks. Use 'all' to include both internal and user-facing tasks, or 'true' to list only internal tasks. All values are available to any team member; access stays governed by task visibility.
     *
     * * `true` - true
     * * `false` - false
     * * `all` - all
     * @minLength 1
     */
    internal?: TasksListInternal
    /**
     * Number of results to return per page.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Filter to tasks whose thread mentions this user ID.
     */
    mentions?: number
    /**
     * The initial index from which to return the results.
     * @minimum 0
     */
    offset?: number
    /**
     * Sort order. '-last_activity_at' is newest activity first, where activity means a thread message or a run starting, streaming, or finishing. Defaults to '-created_at'.
     *
     * * `-created_at` - -created_at
     * * `-last_activity_at` - -last_activity_at
     * @minLength 1
     */
    ordering?: TasksListOrdering
    /**
     * Filter by repository organization
     * @minLength 1
     */
    organization?: string
    /**
     * Filter by origin product
     * @minLength 1
     */
    origin_product?: string
    /**
     * With true, only tasks the requesting user has pinned.
     */
    pinned?: boolean
    /**
     * Filter tasks by the state of their most recent run's pull request, as last observed from GitHub (webhooks plus the CI follow-up snapshot).
     *
     * * `open` - open
     * * `draft` - draft
     * * `merged` - merged
     * * `closed` - closed
     * @minLength 1
     */
    pr_state?: TasksListPrState
    /**
     * Filter by repository name (can include org/repo format)
     * @minLength 1
     */
    repository?: string
    /**
     * Case-insensitive substring search over task title and description. A numeric value also matches the task number. An empty value disables the filter.
     */
    search?: string
    /**
     * Only tasks from any of these sources. Repeat the parameter for each source, or send one comma-joined value or a JSON array. 'posthog_desktop', 'posthog_mobile' and 'posthog_web' match user-created tasks by the client that created them, and a user-created task from no other known client counts as desktop. 'posthog_web' also matches PostHog AI tasks. Any other value matches the task's origin product.
     */
    sources?: TasksListSourcesItem[]
    /**
     * Filter by task run stage
     * @minLength 1
     */
    stage?: string
    /**
     * Filter tasks by the status of their most recent run.
     *
     * * `not_started` - not_started
     * * `queued` - queued
     * * `in_progress` - in_progress
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled
     * @minLength 1
     */
    status?: TasksListStatus
    /**
     * Filter tasks by their own status: queued, running, idle or done.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `idle` - Idle
     * * `done` - Done
     * @minLength 1
     */
    task_status?: TasksListTaskStatus
}

export type TasksListArchived = (typeof TasksListArchived)[keyof typeof TasksListArchived]

export const TasksListArchived = {
    True: 'true',
    False: 'false',
    All: 'all',
} as const

export type TasksListCiStatus = (typeof TasksListCiStatus)[keyof typeof TasksListCiStatus]

export const TasksListCiStatus = {
    Passing: 'passing',
    Failing: 'failing',
    Pending: 'pending',
    None: 'none',
} as const

export type TasksListClientProvenance = (typeof TasksListClientProvenance)[keyof typeof TasksListClientProvenance]

export const TasksListClientProvenance = {
    PosthogDesktop: 'posthog_desktop',
    PosthogMobile: 'posthog_mobile',
    PosthogWeb: 'posthog_web',
} as const

export type TasksListExcludeOriginProduct =
    (typeof TasksListExcludeOriginProduct)[keyof typeof TasksListExcludeOriginProduct]

export const TasksListExcludeOriginProduct = {
    Onboarding: 'onboarding',
    AccountAudit: 'account_audit',
    ErrorTracking: 'error_tracking',
    EvalClusters: 'eval_clusters',
    UserCreated: 'user_created',
    Slack: 'slack',
    SupportQueue: 'support_queue',
    SessionSummaries: 'session_summaries',
    PosthogAi: 'posthog_ai',
    Experiments: 'experiments',
    SignalReport: 'signal_report',
    Autoresearch: 'autoresearch',
    SignalsScout: 'signals_scout',
    ScoutSuggestions: 'scout_suggestions',
    SupportReply: 'support_reply',
    Hogdesk: 'hogdesk',
    ReviewHog: 'review_hog',
    ImageBuilder: 'image_builder',
    Loop: 'loop',
    McpAnalytics: 'mcp_analytics',
    SignalsChat: 'signals_chat',
    TaskAnalysis: 'task_analysis',
    Workflow: 'workflow',
    SpaceSetup: 'space_setup',
    BusinessKnowledge: 'business_knowledge',
    MetricsImport: 'metrics_import',
    KnowledgeWriter: 'knowledge_writer',
    ContextLayer: 'context_layer',
    FeatureFlags: 'feature_flags',
} as const

export type TasksListInternal = (typeof TasksListInternal)[keyof typeof TasksListInternal]

export const TasksListInternal = {
    True: 'true',
    False: 'false',
    All: 'all',
} as const

export type TasksListOrdering = (typeof TasksListOrdering)[keyof typeof TasksListOrdering]

export const TasksListOrdering = {
    CreatedAt: '-created_at',
    LastActivityAt: '-last_activity_at',
} as const

export type TasksListPrState = (typeof TasksListPrState)[keyof typeof TasksListPrState]

export const TasksListPrState = {
    Open: 'open',
    Draft: 'draft',
    Merged: 'merged',
    Closed: 'closed',
} as const

/**
 * * `autoresearch` - autoresearch
 * * `context_layer` - context_layer
 * * `error_tracking` - error_tracking
 * * `eval_clusters` - eval_clusters
 * * `experiments` - experiments
 * * `feature_flags` - feature_flags
 * * `hogdesk` - hogdesk
 * * `image_builder` - image_builder
 * * `knowledge_writer` - knowledge_writer
 * * `loop` - loop
 * * `mcp_analytics` - mcp_analytics
 * * `onboarding` - onboarding
 * * `posthog_ai` - posthog_ai
 * * `posthog_desktop` - posthog_desktop
 * * `posthog_mobile` - posthog_mobile
 * * `posthog_web` - posthog_web
 * * `review_hog` - review_hog
 * * `scout_suggestions` - scout_suggestions
 * * `session_summaries` - session_summaries
 * * `signal_report` - signal_report
 * * `signals_chat` - signals_chat
 * * `signals_scout` - signals_scout
 * * `slack` - slack
 * * `space_setup` - space_setup
 * * `support_queue` - support_queue
 * * `support_reply` - support_reply
 * * `task_analysis` - task_analysis
 * * `workflow` - workflow
 */
export type TasksListSourcesItem = (typeof TasksListSourcesItem)[keyof typeof TasksListSourcesItem]

export const TasksListSourcesItem = {
    Autoresearch: 'autoresearch',
    ContextLayer: 'context_layer',
    ErrorTracking: 'error_tracking',
    EvalClusters: 'eval_clusters',
    Experiments: 'experiments',
    FeatureFlags: 'feature_flags',
    Hogdesk: 'hogdesk',
    ImageBuilder: 'image_builder',
    KnowledgeWriter: 'knowledge_writer',
    Loop: 'loop',
    McpAnalytics: 'mcp_analytics',
    Onboarding: 'onboarding',
    PosthogAi: 'posthog_ai',
    PosthogDesktop: 'posthog_desktop',
    PosthogMobile: 'posthog_mobile',
    PosthogWeb: 'posthog_web',
    ReviewHog: 'review_hog',
    ScoutSuggestions: 'scout_suggestions',
    SessionSummaries: 'session_summaries',
    SignalReport: 'signal_report',
    SignalsChat: 'signals_chat',
    SignalsScout: 'signals_scout',
    Slack: 'slack',
    SpaceSetup: 'space_setup',
    SupportQueue: 'support_queue',
    SupportReply: 'support_reply',
    TaskAnalysis: 'task_analysis',
    Workflow: 'workflow',
} as const

export type TasksListStatus = (typeof TasksListStatus)[keyof typeof TasksListStatus]

export const TasksListStatus = {
    NotStarted: 'not_started',
    Queued: 'queued',
    InProgress: 'in_progress',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

export type TasksListTaskStatus = (typeof TasksListTaskStatus)[keyof typeof TasksListTaskStatus]

export const TasksListTaskStatus = {
    Queued: 'queued',
    Running: 'running',
    Idle: 'idle',
    Done: 'done',
} as const

export type TasksCommentsListParams = {
    /**
     * Artifact id returned by the artifacts endpoint.
     * @minLength 1
     * @maxLength 72
     */
    artifact_id?: string
    /**
     * Opaque cursor returned by the previous page.
     * @minLength 1
     * @maxLength 256
     */
    cursor?: string
    /**
     * Whether to include resolved comment threads.
     */
    include_resolved?: boolean
    /**
     * Maximum number of root comments to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type TasksCommentsRetrieveParams = {
    /**
     * Comment id whose truncated body should continue. Use with content_offset.
     */
    comment_id?: string
    /**
     * Byte offset returned as content_next_offset for the selected comment.
     * @minimum 0
     */
    content_offset?: number
    /**
     * Opaque cursor returned by the previous page.
     * @minLength 1
     * @maxLength 256
     */
    cursor?: string
    /**
     * Maximum number of comments in the thread to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type TasksReviewRetrieveParams = {
    /**
     * Page of changed files.
     * @minimum 1
     * @maximum 100
     */
    page?: number
}

export type TasksRunsListParams = {
    /**
     * Number of results to return per page.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     * @minimum 0
     */
    offset?: number
}

export type TasksRunsArtifactsPreviewRetrieveParams = {
    /**
     * Return a URL whose page runs its scripts. Without it the page renders with scripts off. Refused when scripts_available is false.
     */
    scripts?: boolean
    /**
     * Living artifact version
     */
    version?: number
}

export type TasksRunsLogEntriesRetrieveParams = {
    /**
     * Only return events after this ISO8601 timestamp
     */
    after?: string
    /**
     * With tail_bytes, end the window before this entry index, so a client can page back through older turns: pass the X-Log-Offset of the oldest page it holds.
     * @minimum 0
     */
    before?: number
    /**
     * Comma-separated list of event types to include
     * @minLength 1
     */
    event_types?: string
    /**
     * Comma-separated list of event types to exclude
     * @minLength 1
     */
    exclude_types?: string
    /**
     * Return at most this many entries from start, which defaults to 0. A page also stops before it passes 16 MiB, so it can hold fewer entries. X-Log-Offset is the index of the first entry, and X-Log-Count is the number of entries, counting only the matching entries when a filter is given. More entries remain while X-Log-Offset plus the number of returned entries is below X-Log-Count. Cannot be combined with tail_bytes or before.
     * @minimum 1
     * @maximum 5000
     */
    limit?: number
    /**
     * 'jsonl' returns the entries as JSONL text. 'json' returns a page read as a JSON object with entries, offset and count, for clients that read only JSON. Without limit, a JSON page holds at most 1000 entries. An entry that is not valid JSON comes back as an object with its text in unparseable_line. Cannot be combined with tail_bytes or before.
     *
     * * `jsonl` - jsonl
     * * `json` - json
     * @minLength 1
     */
    output?: TasksRunsLogEntriesRetrieveOutput
    /**
     * 'chain' returns the run's whole history: the logs of the runs it continues, oldest first, then its own log. 'run' returns only this run's own log. It applies to the full log, every slice and every page.
     *
     * * `chain` - chain
     * * `run` - run
     * @minLength 1
     */
    scope?: TasksRunsLogEntriesRetrieveScope
    /**
     * Return every entry from this index to the end, with no preamble, so a client that holds the entries before it can catch up after a disconnect: pass the X-Log-Count of its last read. With tail_bytes, when those entries are too large, the response holds the latest turns as tail_bytes alone returns them, and X-Log-Offset is greater than start. With after, event_types or exclude_types, the index counts only the matching entries.
     * @minimum 0
     */
    start?: number
    /**
     * Return only the latest turns of the log: the shortest suffix that starts at a user turn and holds at least this many bytes. The X-Log-Offset and X-Log-Count headers give the index of the first tail entry and the size of the full log. The slice starts with X-Log-Preamble earlier entries that still set run state, such as the run start, usage, mode, commands and open permission requests. X-Log-Turns-Before counts the user turns before the slice, so a client numbers turns the way the full log does.
     * @minimum 1
     */
    tail_bytes?: number
    /**
     * 'full' returns every entry as stored. 'thread' drops the duplicate tool response copy in _meta.claudeCode.toolResponse and keeps only its decisionReason and message, for clients that render the conversation. It applies to the full log and to every slice.
     *
     * * `full` - full
     * * `thread` - thread
     * @minLength 1
     */
    view?: TasksRunsLogEntriesRetrieveView
}

export type TasksRunsLogEntriesRetrieveOutput =
    (typeof TasksRunsLogEntriesRetrieveOutput)[keyof typeof TasksRunsLogEntriesRetrieveOutput]

export const TasksRunsLogEntriesRetrieveOutput = {
    Jsonl: 'jsonl',
    Json: 'json',
} as const

export type TasksRunsLogEntriesRetrieveScope =
    (typeof TasksRunsLogEntriesRetrieveScope)[keyof typeof TasksRunsLogEntriesRetrieveScope]

export const TasksRunsLogEntriesRetrieveScope = {
    Chain: 'chain',
    Run: 'run',
} as const

export type TasksRunsLogEntriesRetrieveView =
    (typeof TasksRunsLogEntriesRetrieveView)[keyof typeof TasksRunsLogEntriesRetrieveView]

export const TasksRunsLogEntriesRetrieveView = {
    Full: 'full',
    Thread: 'thread',
} as const

export type TasksRunsStreamRetrieveParams = {
    /**
     * Set to `latest` to skip the event backlog and only receive events published after connecting.
     */
    start?: string
}

export type TasksRunsStreamTokenRetrieveParams = {
    /**
     * Set to true when the client can rebuild the run from its durable log after the agent-proxy reports a trimmed stream cursor. Without it, runs that keep only a short live tail in Redis are read from the Django endpoint, which replays the durable backlog itself.
     */
    resync?: boolean
}

export type TasksRunsLivingArtifactsVersionContentParams = {
    /**
     * Set to true to save the version. A stored file then redirects to a short-lived presigned URL, so a large file never passes through the app. Leave unset for an inline preview.
     */
    download?: boolean
}

export type TasksThreadMessagesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TasksConfigListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TasksModelsRetrieveParams = {
    /**
     * Also list the models a run may still use that no picker offers, such as older versions of a model family. Each row's `offered` field tells the two apart. Defaults to false.
     */
    include_unoffered?: boolean
}

export type TasksRepositoryReadinessRetrieveParams = {
    refresh?: boolean
    /**
     * Repository in org/repo format
     * @minLength 1
     */
    repository: string
    /**
     * @minimum 1
     * @maximum 30
     */
    window_days?: number
}

export type TasksSearchRetrieveParams = {
    /**
     * Maximum number of results to return.
     * @minimum 1
     * @maximum 50
     */
    limit?: number
    /**
     * Text or exact identifier to search for.
     * @minLength 1
     * @maxLength 512
     */
    q: string
}

export type TasksSlackThreadContextRetrieveParams = {
    /**
     * Full Slack permalink to any message in the thread (e.g. https://posthog.slack.com/archives/C…/p1779956938619299). Replies inside the thread are accepted too — the `thread_ts` query param (when present) takes precedence over the in-path message ts.
     * @minLength 1
     */
    url: string
}

export type TasksSummariesCreateParams = {
    /**
     * Page size for the paginated response.
     */
    limit?: number
    /**
     * Offset into the result set for pagination.
     */
    offset?: number
}
