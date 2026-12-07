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
 * * `redis` - redis
 * * `miss` - miss
 */
export type StaffCacheSourceEnumApi = (typeof StaffCacheSourceEnumApi)[keyof typeof StaffCacheSourceEnumApi]

export const StaffCacheSourceEnumApi = {
    Redis: 'redis',
    Miss: 'miss',
} as const

export interface StaffCacheEntryStatusApi {
    /** 'redis' when a warm entry is cached, or 'miss' when nothing is cached in Redis.
     *
     * * `redis` - redis
     * * `miss` - miss */
    source: StaffCacheSourceEnumApi
    /**
     * Number of flags in the cached payload, or null on a miss.
     * @nullable
     */
    flag_count: number | null
}

export interface StaffCacheTeamStatusApi {
    /** Team id. */
    team_id: number
    /** Status of the /flags evaluation cache. */
    evaluation: StaffCacheEntryStatusApi
    /** Status of the /flags/definitions local-eval cache. */
    definitions: StaffCacheEntryStatusApi
}

export interface StaffCacheStatusResponseApi {
    /** Per-team cache status. */
    results: StaffCacheTeamStatusApi[]
}

/**
 * * `evaluation` - evaluation
 * * `definitions` - definitions
 */
export type StaffCacheKindEnumApi = (typeof StaffCacheKindEnumApi)[keyof typeof StaffCacheKindEnumApi]

export const StaffCacheKindEnumApi = {
    Evaluation: 'evaluation',
    Definitions: 'definitions',
} as const

export interface StaffCacheMutationApi {
    /**
     * Team ids to act on (max 50 per request).
     * @maxItems 50
     */
    team_ids: number[]
    /** Which logical caches to act on: 'evaluation' (the /flags cache) and/or 'definitions' (the /flags/definitions local-eval cache). Defaults to both. */
    caches?: StaffCacheKindEnumApi[]
}

export interface StaffCacheMutationResponseApi {
    /** Team ids for which the requested action's tasks were enqueued. */
    queued_team_ids: number[]
    /** Requested team ids that do not exist. */
    not_found_team_ids: number[]
}

/**
 * Raw cached payload as stored in Redis, or null on a miss.
 * @nullable
 */
export type StaffCacheEntryResponseApiData = { [key: string]: unknown } | null

export interface StaffCacheEntryResponseApi {
    /** Team id. */
    team_id: number
    /** Which cache this entry is for.
     *
     * * `evaluation` - evaluation
     * * `definitions` - definitions */
    cache: StaffCacheKindEnumApi
    /** 'redis' when a warm entry is cached, or 'miss' when nothing is cached in Redis.
     *
     * * `redis` - redis
     * * `miss` - miss */
    source: StaffCacheSourceEnumApi
    /**
     * Raw cached payload as stored in Redis, or null on a miss.
     * @nullable
     */
    data: StaffCacheEntryResponseApiData
}

/**
 * * `running` - running
 * * `completed` - completed
 * * `cancelled` - cancelled
 */
export type FlagsWarmRunStateEnumApi = (typeof FlagsWarmRunStateEnumApi)[keyof typeof FlagsWarmRunStateEnumApi]

export const FlagsWarmRunStateEnumApi = {
    Running: 'running',
    Completed: 'completed',
    Cancelled: 'cancelled',
} as const

/**
 * * `all_teams` - all_teams
 * * `teams_with_flags` - teams_with_flags
 */
export type FlagsWarmRunScopeEnumApi = (typeof FlagsWarmRunScopeEnumApi)[keyof typeof FlagsWarmRunScopeEnumApi]

export const FlagsWarmRunScopeEnumApi = {
    AllTeams: 'all_teams',
    TeamsWithFlags: 'teams_with_flags',
} as const

export interface StaffWarmRunApi {
    /** Unique id of the warm-all run. */
    run_id: string
    /** 'running' while the warmer is working, 'completed' when it finished (per-team failures are counted, not fatal), or 'cancelled' when a cancel request was honored.
     *
     * * `running` - running
     * * `completed` - completed
     * * `cancelled` - cancelled */
    state: FlagsWarmRunStateEnumApi
    /** Which teams the run covers: every team, or only teams that have ever had a flag.
     *
     * * `all_teams` - all_teams
     * * `teams_with_flags` - teams_with_flags */
    scope: FlagsWarmRunScopeEnumApi
    /** Number of teams the run will warm. */
    total: number
    /** Teams processed so far (successful + failed). */
    processed: number
    /** Teams whose evaluation cache was rebuilt successfully. */
    successful: number
    /** Teams whose rebuild failed; details are in the warmer's logs. */
    failed: number
    /**
     * Highest team id dispatched so far — a resume cursor for operators re-running the warmer.
     * @nullable
     */
    last_team_id: number | null
    /** When the run started. */
    started_at: string
    /** Heartbeat: last time the warmer reported progress. */
    updated_at: string
    /** True when the run claims to be running but its heartbeat stopped — the warmer process likely died without writing a final state. */
    is_stale: boolean
    /** True when a cancel has been requested for this run but the warmer has not yet honored it. */
    cancel_requested: boolean
}

export interface StaffWarmRunResponseApi {
    /** Most recent warm-all run, or null when none has been recorded (or the dedicated flags cache is not configured). */
    run: StaffWarmRunApi | null
}

export interface StaffWarmRunCancelResponseApi {
    /** Id of the run the cancel request targets. */
    run_id: string
    /** Always true on success. */
    cancel_requested: boolean
}

/**
 * * `1` - Legacy
 * * `2` - Explicit
 */
export type PropertyMatchingVersionEnumApi =
    (typeof PropertyMatchingVersionEnumApi)[keyof typeof PropertyMatchingVersionEnumApi]

export const PropertyMatchingVersionEnumApi = {
    Number1: 1,
    Number2: 2,
} as const

export type FlagEvaluationsModeEnumApi = (typeof FlagEvaluationsModeEnumApi)[keyof typeof FlagEvaluationsModeEnumApi]

export const FlagEvaluationsModeEnumApi = {
    Number0: 0,
    Number1: 1,
    Number2: 2,
} as const

export interface StaffTeamConfigApi {
    /** Team id. */
    team_id: number
    /** Whether this team's SDKs receive the slim $feature_flag_called event shape (omitting fields only needed for experiments) instead of the full legacy shape. */
    minimal_flag_called_events: boolean
    /** Property matching semantics used by /flags, local evaluation, and cohort generation.
     *
     * * `1` - Legacy
     * * `2` - Explicit */
    property_matching_version: PropertyMatchingVersionEnumApi
    /** Whether a property whose value is null counts as not set for the is_set and is_not_set operators, as it does in insights and cohorts. False means a null value counts as set. */
    null_counts_as_not_set: boolean
    /**
     * Per-team override for the maximum number of feature flags this team may create, or null when the team uses the global default.
     * @nullable
     */
    max_feature_flags_override: number | null
    /** The flag-count limit actually enforced for this team: the override when one is set, otherwise the global MAX_FEATURE_FLAGS_PER_TEAM setting. */
    effective_max_feature_flags: number
    /** Which table the $feature_flag_called data of this team's organization is read from. Every team of an organization shares one mode. 0 reads events. 1 reads flag_evaluations for the flag Usage tab, the per-project counts on a flag's Projects tab, events lists filtered to only $feature_flag_called, such as the Activity page, and the flag call and experiment enrollment counts on the home page. On 1, a HogQL query, such as an insight, also reads flag_evaluations when it pins $feature_flag_called and $feature_flag to string keys, and its date range starts within the table's coverage. Other queries, including default experiment exposures, read events. 1 also hides $feature_flag_called from event pickers, and refuses a new action step on it and a new cohort criterion on it that the batch calculation would read from events. 2 also stops ingestion writing $feature_flag_called to events for the teams it copies to flag_evaluations, which on PostHog Cloud is every team outside INGESTION_FLAG_EVALUATIONS_EXCLUDED_TEAMS, unless the organization keeps writing flag calls to events. With that kept, every reader behaves as described here, and FLAG_EVALUATIONS_READS_FORCE_EVENTS moves the organization back to events. The events copy starts when that takes effect and holds no earlier calls, so a read that moves back to events misses the calls only flag_evaluations holds. On 2, a HogQL query reads flag_evaluations for any date range and fails when it can't, a query that mixes flag calls with other events reads both tables, real-time cohorts refuse new flag-call criteria, and flags keep no last called time unless it syncs from flag_evaluations. On PostHog Cloud the table is available in SQL on every mode. Self-hosted, it is available on 1 and 2. This is the stored mode: while the FLAG_EVALUATIONS_READS_FORCE_EVENTS instance setting is on, an organization on 1, or on 2 with its events writes kept, reads events anyway. An organization on 0 or 1 whose every team reads the native JSON events table reads as 2 with its events writes kept, so that setting moves it back to events as well.
     *
     * * `0` - Events
     * * `1` - Read flag evaluations
     * * `2` - Flag evaluations only */
    flag_evaluations_mode: FlagEvaluationsModeEnumApi
    /** Whether ingestion keeps writing $feature_flag_called to the events table for the organization of this team while it is on mode 2. Always false on modes 0 and 1. */
    keep_writing_flag_calls_to_events: boolean
    /** Number of feature flags the team has today, excluding soft-deleted ones, counted the same way the limit is enforced. */
    feature_flag_count: number
}

export interface StaffTeamConfigListResponseApi {
    /** Per-team feature-flags config. */
    results: StaffTeamConfigApi[]
}

export interface StaffTeamConfigMutationApi {
    /** Team id to update. Exactly one team per request. */
    team_id: number
    /** New value for the team's minimal_flag_called_events setting. Omit to leave it unchanged. Only set true after confirming that team's SDK versions support the slim $feature_flag_called event shape. */
    minimal_flag_called_events?: boolean
    /** New property matching version for the team. Version 1 preserves legacy behavior. Version 2 uses explicit scalar and array equality. Only set version 2 after confirming that the team's local-evaluation SDK versions support it. Omit to leave it unchanged.
     *
     * * `1` - Legacy
     * * `2` - Explicit */
    property_matching_version?: PropertyMatchingVersionEnumApi
    /** New value for the team's null_counts_as_not_set setting. True makes a property whose value is null count as not set for is_set and is_not_set, which changes the results of flags that use those operators on null values. Omit to leave it unchanged. */
    null_counts_as_not_set?: boolean
    /**
     * New per-team flag-count limit (1-20,000). Send null to clear the override so the team falls back to the global default. Omit to leave it unchanged.
     * @minimum 1
     * @maximum 20000
     * @nullable
     */
    max_feature_flags_override?: number | null
}

export interface StaffFlagEvaluationsModeMutationApi {
    /** Target flag_evaluations mode. 0 reads events. 1 reads flag_evaluations for the flag Usage tab, the per-project counts on a flag's Projects tab, events lists filtered to only $feature_flag_called, such as the Activity page, and the flag call and experiment enrollment counts on the home page. On 1, a HogQL query, such as an insight, also reads flag_evaluations when it pins $feature_flag_called and $feature_flag to string keys, and its date range starts within the table's coverage. Other queries, including default experiment exposures, read events. 1 also hides $feature_flag_called from event pickers, and refuses a new action step on it and a new cohort criterion on it that the batch calculation would read from events. 2 also stops ingestion writing $feature_flag_called to events for the teams it copies to flag_evaluations, which on PostHog Cloud is every team outside INGESTION_FLAG_EVALUATIONS_EXCLUDED_TEAMS, unless the organization keeps writing flag calls to events. With that kept, every reader behaves as described here, and FLAG_EVALUATIONS_READS_FORCE_EVENTS moves the organization back to events. The events copy starts when that takes effect and holds no earlier calls, so a read that moves back to events misses the calls only flag_evaluations holds. On 2, a HogQL query reads flag_evaluations for any date range and fails when it can't, a query that mixes flag calls with other events reads both tables, real-time cohorts refuse new flag-call criteria, and flags keep no last called time unless it syncs from flag_evaluations. On PostHog Cloud the table is available in SQL on every mode. Self-hosted, it is available on 1 and 2.
     *
     * * `0` - Events
     * * `1` - Read flag evaluations
     * * `2` - Flag evaluations only */
    flag_evaluations_mode: FlagEvaluationsModeEnumApi
    /**
     * Teams whose organizations to move (max 50). The mode belongs to the organization, so the write moves every team of each organization that owns one of these teams.
     * @minItems 1
     * @maxItems 50
     */
    team_ids: number[]
    /** Also lower organizations that are above the target mode. Lowering an organization from 2 restarts the events writes that ingestion stopped for its teams. The events table keeps a gap for those teams for the time the organization spent on 2. */
    allow_downgrade?: boolean
    /** Only for mode 2. Ingestion keeps writing $feature_flag_called to the events table, while every reader behaves as on mode 2. The events copy starts when this takes effect and holds no earlier calls, so a read that moves back to events misses the calls only flag_evaluations holds. Any other mode clears it. */
    keep_writing_flag_calls_to_events?: boolean
    /** Report what the write would change, and write nothing. */
    dry_run?: boolean
}

export interface StaffOrganizationModeChangeApi {
    /** The organization's mode before the write.
     *
     * * `0` - Events
     * * `1` - Read flag evaluations
     * * `2` - Flag evaluations only */
    current_mode: FlagEvaluationsModeEnumApi
    /** The target mode.
     *
     * * `0` - Events
     * * `1` - Read flag evaluations
     * * `2` - Flag evaluations only */
    target_mode: FlagEvaluationsModeEnumApi
    /** Organization id. */
    organization_id: string
    /** Organization name. */
    organization_name: string
    /** Teams of the organization. They all read the organization's mode. */
    team_count: number
    /** Running experiments of the organization that read $feature_flag_called from events without its $experiment_exposure copy: through an exposure action, an activation, or a metric. Mode 2 stops those events writes unless they are kept, and either way the events copy lacks the calls from before the writes stopped or were kept. */
    running_experiments_needing_flag_calls_in_events: number
    /** True when ingestion kept writing $feature_flag_called to events for the organization before the write. */
    current_keeps_events_writes: boolean
    /** True when ingestion keeps writing $feature_flag_called to events for the organization after the write. */
    target_keeps_events_writes: boolean
    /** True when the write moved the organization to the target mode, or would on a dry run. */
    changed: boolean
    /** True when the organization is above the target mode and stays there, because allow_downgrade is not set. */
    left_above_mode: boolean
}

export interface StaffFlagEvaluationsModeResponseApi {
    /** The target mode of the request.
     *
     * * `0` - Events
     * * `1` - Read flag evaluations
     * * `2` - Flag evaluations only */
    flag_evaluations_mode: FlagEvaluationsModeEnumApi
    /** True when the request wrote nothing. */
    dry_run: boolean
    /** One entry per organization the request covers, oldest organization first. */
    organizations: StaffOrganizationModeChangeApi[]
}

export interface StaffTeamResultApi {
    /** Team id. */
    id: number
    /** Team name. */
    name: string
    /** Team api_token (used as the flags evaluation cache key). */
    api_token: string
    /** Organization uuid that owns the team. */
    organization_id: string
    /** Organization name that owns the team. */
    organization_name: string
    /** Project id the team belongs to. */
    project_id: number
    /**
     * Project root team id when this team is an environment, or null when it is the root. The flag limit is set on the root, so a team with this set cannot take an override.
     * @nullable
     */
    parent_team_id: number | null
}

export interface StaffTeamSearchResponseApi {
    /** Matching teams. */
    results: StaffTeamResultApi[]
}

export interface CopyFlagsRequestApi {
    /** Key of the feature flag to copy */
    feature_flag_key: string
    /** Source project ID to copy the flag from */
    from_project: number
    /**
     * List of target project IDs to copy the flag to
     * @minItems 1
     * @maxItems 50
     */
    target_project_ids: number[]
    /** Whether to also copy scheduled changes for this flag */
    copy_schedule?: boolean
    /** Whether to force the copied flag to be disabled in target projects, ignoring the source flag's enabled status */
    disable_copied_flag?: boolean
    /** Whether to also copy missing feature flags that this flag depends on */
    copy_dependencies?: boolean
}

export interface CopyFlagsSuccessItemApi {
    /** ID of the created feature flag */
    id: number
    /** Key of the feature flag */
    key: string
    /** Name of the feature flag */
    name: string
    /** Whether the flag is active */
    active: boolean
    /** Team ID the flag was copied to */
    team_id: number
    /** True when a flag with the same key already existed in the target project and was overwritten with the copied configuration, false when a new flag was created */
    updated_existing: boolean
    /** Warnings for flag dependencies that were dropped because no matching active flag exists in the target project */
    flag_dependency_warnings?: string[]
    /** Warning emitted when schedules failed to copy or existing target schedules may affect the copied flag */
    schedule_copy_warning?: string
    /** Dependency flag keys that were copied before this flag */
    copied_dependency_keys?: string[]
    /** Warnings emitted while copying dependency flags */
    dependency_copy_warnings?: string[]
}

export interface CopyFlagsResultApi {
    /** Project ID (present on failure) */
    project_id?: number
    /** Error message (present on failure) */
    error_message?: string
    /** True when the copy was not applied because the target project's approval policy requires approval; a change request has been created and the copy will apply once approved */
    approval_pending?: boolean
    /** ID of the pending change request created in the target project (present when approval_pending is true) */
    change_request_id?: string
}

export interface CopyFlagsResponseApi {
    /** List of successfully copied flags */
    success: CopyFlagsSuccessItemApi[]
    /** List of failed copy attempts */
    failed: CopyFlagsResultApi[]
}

export interface ErrorResponseApi {
    /** Error message */
    error: string
}

export interface CopyFlagsDependencyRequirementsRequestApi {
    /** Key of the feature flag to check */
    feature_flag_key: string
    /** Source project ID to copy the flag from */
    from_project: number
    /**
     * List of target project IDs to check dependency copy eligibility for
     * @minItems 1
     * @maxItems 50
     */
    target_project_ids: number[]
}

export interface CopyFlagsDependencyRequirementsResponseApi {
    /** Whether dependencies can be automatically copied */
    can_copy_dependencies: boolean
    /** Total number of transitive source dependency flags */
    dependency_count: number
    /** Dependency flag keys that would be copied because they are missing from a target project */
    copied_dependency_keys: string[]
    /** Dependency flag keys that already have an active same-key flag in every target project */
    reused_dependency_keys: string[]
    /** Reasons dependency copying is unavailable or needs user attention */
    warnings: string[]
    /** Primary human-readable eligibility result */
    reason: string
}

export interface DeleteFlagInProjectsRequestApi {
    /** Key of the feature flag to delete */
    feature_flag_key: string
    /**
     * IDs of the projects to delete the flag from. All of them must belong to this organization.
     * @minItems 1
     * @maxItems 50
     */
    project_ids: number[]
}

export interface DeletedFlagInProjectApi {
    /** Project the flag was deleted from */
    project_id: number
    /** ID of the deleted feature flag */
    flag_id: number
}

export interface FailedFlagDeleteInProjectApi {
    /** Project where the flag was not deleted */
    project_id: number
    /** Why the flag was not deleted from this project */
    error_message: string
}

export interface DeleteFlagInProjectsResponseApi {
    /** Projects the flag was deleted from */
    deleted: DeletedFlagInProjectApi[]
    /** Projects where the flag was not deleted */
    failed: FailedFlagDeleteInProjectApi[]
}

export interface OrganizationFeatureFlagRowApi {
    /** ID of the representative feature flag for this key */
    id: number
    /** Team ID the representative feature flag belongs to */
    team_id: number
    /** Feature flag key, unique within the compared projects */
    key: string
    /** Human-readable name of the representative feature flag */
    name: string
    /** Whether the representative feature flag is enabled */
    active: boolean
    /** Release condition filters of the representative feature flag */
    filters: unknown
}

export interface OrganizationFeatureFlagKeysResponseApi {
    /** Total number of distinct flag keys across the compared projects */
    count: number
    /**
     * URL for the next page of results, or null if none
     * @nullable
     */
    next: string | null
    /**
     * URL for the previous page of results, or null if none
     * @nullable
     */
    previous: string | null
    /** One representative flag per distinct key across the compared projects */
    results: OrganizationFeatureFlagRowApi[]
}

export interface EvaluationContextSuggestionRequestApi {
    /**
     * Name of the evaluation context to hide from (POST) or restore to (DELETE) the flag editor's suggestion list. Case-insensitive and whitespace-trimmed.
     * @maxLength 255
     */
    context_name: string
}

export interface EvaluationContextSuggestionResponseApi {
    /** Whether the suggestion visibility change was applied. */
    success: boolean
    /** Normalized name of the affected evaluation context. */
    name: string
    /** Whether the context is now hidden from the flag editor's suggestion list. */
    hidden_from_suggestions: boolean
}

export interface ReplicationLinkProjectApi {
    /** ID of the project. */
    id: number
    /** Name of the project. */
    name: string
}

export interface FeatureFlagReplicationLinkApi {
    /** ID of the link. */
    readonly id: number
    /** The project that sends flags. Null when you can't access it. */
    source_project: ReplicationLinkProjectApi | null
    /** The project that receives flags. Null when you can't access it. */
    target_project: ReplicationLinkProjectApi | null
    /** When the projects were linked. */
    readonly created_at: string
}

export interface CreateFeatureFlagReplicationLinkApi {
    /** ID of the project that receives flags from this project. It must be in the same organization, must not send flags, and must not receive flags from another project. */
    target_project_id: number
}

/**
 * * `remote_evaluation` - remote_evaluation
 * * `local_evaluation` - local_evaluation
 */
export type FeatureFlagRequestTypeEnumApi =
    (typeof FeatureFlagRequestTypeEnumApi)[keyof typeof FeatureFlagRequestTypeEnumApi]

export const FeatureFlagRequestTypeEnumApi = {
    RemoteEvaluation: 'remote_evaluation',
    LocalEvaluation: 'local_evaluation',
} as const

export interface FeatureFlagRequestUsageItemApi {
    /** Remote flag evaluation or local flag-definition request.
     *
     * * `remote_evaluation` - remote_evaluation
     * * `local_evaluation` - local_evaluation */
    request_type: FeatureFlagRequestTypeEnumApi
    /** Start of the UTC billing-aggregation bucket. Hourly buckets approximate request time. */
    bucket: string
    /** SDK family parsed from the request user agent. */
    sdk: string
    /** Number of billable requests in this bucket. */
    request_count: number
    /** Estimated billing units. Local evaluation requests count as 10 units each, except 304 Not Modified responses, which count as 1. */
    billing_units: number
}

export interface FeatureFlagRequestUsageResponseApi {
    /** Feature flag request usage by SDK. */
    results: FeatureFlagRequestUsageItemApi[]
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

export interface FeatureFlagExperimentSetMetadataApi {
    /** ID of the experiment linked to this flag. */
    id: number
    /** Name of the experiment linked to this flag. */
    name: string
    /** Whether the experiment is currently running (started and not yet stopped). A running experiment blocks deletion of the linked flag. */
    is_running: boolean
    /**
     * The experiment rule of the flag that this experiment runs on, for a flag with rules. A rule runs one experiment.
     * @nullable
     */
    feature_flag_rule_id: string | null
}

/**
 * * `feature_flags` - feature_flags
 * * `experiments` - experiments
 * * `surveys` - surveys
 * * `early_access_features` - early_access_features
 * * `web_experiments` - web_experiments
 * * `product_tours` - product_tours
 */
export type CreationContextEnumApi = (typeof CreationContextEnumApi)[keyof typeof CreationContextEnumApi]

export const CreationContextEnumApi = {
    FeatureFlags: 'feature_flags',
    Experiments: 'experiments',
    Surveys: 'surveys',
    EarlyAccessFeatures: 'early_access_features',
    WebExperiments: 'web_experiments',
    ProductTours: 'product_tours',
} as const

/**
 * * `server` - Server
 * * `client` - Client
 * * `all` - All
 */
export type EvaluationRuntimeEnumApi = (typeof EvaluationRuntimeEnumApi)[keyof typeof EvaluationRuntimeEnumApi]

export const EvaluationRuntimeEnumApi = {
    Server: 'server',
    Client: 'client',
    All: 'all',
} as const

/**
 * * `distinct_id` - User ID (default)
 * * `device_id` - Device ID
 */
export type BucketingIdentifierEnumApi = (typeof BucketingIdentifierEnumApi)[keyof typeof BucketingIdentifierEnumApi]

export const BucketingIdentifierEnumApi = {
    DistinctId: 'distinct_id',
    DeviceId: 'device_id',
} as const

/**
 * * `conditions` - Release conditions
 * * `payloads` - Payloads
 */
export type FeatureFlagReplicatedPartEnumApi =
    (typeof FeatureFlagReplicatedPartEnumApi)[keyof typeof FeatureFlagReplicatedPartEnumApi]

export const FeatureFlagReplicatedPartEnumApi = {
    Conditions: 'conditions',
    Payloads: 'payloads',
} as const

/**
 * * `pending` - Pending
 * * `synced` - Synced
 * * `failed` - Failed
 * * `detached` - Detached
 */
export type FeatureFlagReplicaStatusEnumApi =
    (typeof FeatureFlagReplicaStatusEnumApi)[keyof typeof FeatureFlagReplicaStatusEnumApi]

export const FeatureFlagReplicaStatusEnumApi = {
    Pending: 'pending',
    Synced: 'synced',
    Failed: 'failed',
    Detached: 'detached',
} as const

export interface FeatureFlagReplicationTargetApi {
    /** ID of the project the flag replicates to. */
    project_id: number
    /**
     * Name of that project. Null when you can't access it.
     * @nullable
     */
    project_name: string | null
    /** pending until the first sync, synced, or failed (last_error says why). An edit to the replica in that project doesn't detach it: the next sync overwrites what replicates, and keeps that project's on/off and rollout.
     *
     * * `pending` - Pending
     * * `synced` - Synced
     * * `failed` - Failed
     * * `detached` - Detached */
    status: FeatureFlagReplicaStatusEnumApi
    /**
     * ID of the replica in that project, once the sync created it. Null when you can't access it.
     * @nullable
     */
    replica_flag_id: number | null
    /**
     * When the replica last received this flag.
     * @nullable
     */
    last_synced_at: string | null
    /**
     * Why the last sync to that project failed. Null when you can't access it.
     * @nullable
     */
    last_error: string | null
    /** The parts of the flag that the replica in that project keeps in sync. */
    replicated_parts: FeatureFlagReplicatedPartEnumApi[]
}

export interface FeatureFlagReplicaSourceApi {
    /**
     * ID of the flag this replica replicates. Null when you can't access its project.
     * @nullable
     */
    flag_id: number | null
    /**
     * Key of that flag. Null when you can't access its project.
     * @nullable
     */
    flag_key: string | null
    /** ID of the project that flag is in. */
    project_id: number
    /**
     * Name of that project. Null when you can't access it.
     * @nullable
     */
    project_name: string | null
}

export type FeatureFlagApiFilters = { [key: string]: unknown }

export type FeatureFlagApiSurveys = { [key: string]: unknown }

export type FeatureFlagApiFeatures = { [key: string]: unknown }

/**
 * Serializer mixin that handles tags for objects.
 */
export interface FeatureFlagApi {
    readonly id: number
    /** contains the description for the flag (field name `name` is kept for backwards-compatibility) */
    name?: string
    /** @maxLength 400 */
    key: string
    filters?: FeatureFlagApiFilters
    deleted?: boolean
    active?: boolean
    /** Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`). */
    archived?: boolean
    readonly created_by: UserBasicApi
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    version?: number
    readonly last_modified_by: UserBasicApi
    /** @nullable */
    ensure_experience_continuity?: boolean | null
    readonly experiment_set: readonly number[]
    readonly experiment_set_metadata: readonly FeatureFlagExperimentSetMetadataApi[]
    readonly surveys: FeatureFlagApiSurveys
    readonly features: FeatureFlagApiFeatures
    readonly can_edit: boolean
    tags?: unknown[]
    evaluation_contexts?: unknown[]
    /**
     * Legacy dashboard of saved usage insights for this flag, or null if it has none. Usage charts are on the flag's Usage tab. The API does not create these dashboards.
     * @nullable
     */
    readonly usage_dashboard: number | null
    analytics_dashboards?: number[]
    /** @nullable */
    has_enriched_analytics?: boolean | null
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
    /** Indicates the origin product of the feature flag. Choices: 'feature_flags', 'experiments', 'surveys', 'early_access_features', 'web_experiments', 'product_tours'.
     *
     * * `feature_flags` - feature_flags
     * * `experiments` - experiments
     * * `surveys` - surveys
     * * `early_access_features` - early_access_features
     * * `web_experiments` - web_experiments
     * * `product_tours` - product_tours */
    creation_context?: CreationContextEnumApi
    /** @nullable */
    is_remote_configuration?: boolean | null
    /** @nullable */
    has_encrypted_payloads?: boolean | null
    /** Staleness classification: ACTIVE, STALE, ARCHIVED, DELETED or UNKNOWN. This is not the serving state. Read the `active` field for that. A disabled flag that is not archived or deleted reports ACTIVE, because disabled flags are not evaluated for staleness. */
    readonly status: string
    /** Specifies where this feature flag should be evaluated
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi | BlankEnumApi | null
    /** Identifier used for bucketing users into rollout and variants
     *
     * * `distinct_id` - User ID (default)
     * * `device_id` - Device ID */
    bucketing_identifier?: BucketingIdentifierEnumApi | BlankEnumApi | null
    /**
     * Last time this feature flag was called (from $feature_flag_called events)
     * @nullable
     */
    readonly last_called_at: string | null
    _create_in_folder?: string
    /** Check if any team gates session recording on this flag, by linked flag or trigger group. */
    readonly is_used_in_replay_settings: boolean
    /** Whether this flag can back an experiment: multivariate with 2 to 20 variants, or, for a flag with rules, an experiment rule with 2 to 20 variants. */
    readonly is_eligible_for_experiment: boolean
    /**
     * IDs of the projects this flag replicates to, at most 50. Each one must receive flags from this project. The name, the key, the variants and the parts in replicated_parts replicate. On/off and rollout percentages stay per project, a new replica starts off, and a new condition arrives in a replica at 0%. Send the full list: a project left out stops receiving changes, and its replica becomes a normal flag.
     * @maxItems 50
     */
    replicate_to?: number[]
    /** The parts of this flag that its replicas keep in sync: conditions (the release conditions) and payloads. A part left out arrives only when the sync creates a replica, and after that each project keeps its own. A variant that is new to a replica still brings its payload. Defaults to every part when the flag starts replicating, and to the parts it keeps in sync after that. */
    replicated_parts?: FeatureFlagReplicatedPartEnumApi[]
    /** Confirm that a flag with the same key in a project in replicate_to becomes a replica. It keeps its on/off state, and only its conditions identical to this flag's keep their rollout. */
    take_over_existing_flags?: boolean
    /**
     * Only for a flag that replicates: one ID per release condition, in the order of filters.groups, so each project keeps its rollout of a condition after an edit. Send the IDs you read, and null for a new condition. Without them, a save may change only one condition at a time.
     * @nullable
     */
    condition_ids?: (string | null)[] | null
    /** The projects this flag replicates to, with the state of each replica. */
    readonly replication: readonly FeatureFlagReplicationTargetApi[]
    /** The flag this flag replicates in another project, or null when it isn't a replica. */
    readonly replica_of: FeatureFlagReplicaSourceApi | null
}

export interface PaginatedFeatureFlagListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: FeatureFlagApi[]
}

/**
 * * `cohort` - cohort
 * * `person` - person
 * * `group` - group
 */
export type PropertyGroupTypeEnumApi = (typeof PropertyGroupTypeEnumApi)[keyof typeof PropertyGroupTypeEnumApi]

export const PropertyGroupTypeEnumApi = {
    Cohort: 'cohort',
    Person: 'person',
    Group: 'group',
} as const

/**
 * * `exact` - exact
 * * `is_not` - is_not
 * * `icontains` - icontains
 * * `not_icontains` - not_icontains
 * * `starts_with` - starts_with
 * * `not_starts_with` - not_starts_with
 * * `ends_with` - ends_with
 * * `not_ends_with` - not_ends_with
 * * `regex` - regex
 * * `not_regex` - not_regex
 * * `gt` - gt
 * * `gte` - gte
 * * `lt` - lt
 * * `lte` - lte
 */
export type FeatureFlagFilterPropertyGenericSchemaOperatorEnumApi =
    (typeof FeatureFlagFilterPropertyGenericSchemaOperatorEnumApi)[keyof typeof FeatureFlagFilterPropertyGenericSchemaOperatorEnumApi]

export const FeatureFlagFilterPropertyGenericSchemaOperatorEnumApi = {
    Exact: 'exact',
    IsNot: 'is_not',
    Icontains: 'icontains',
    NotIcontains: 'not_icontains',
    StartsWith: 'starts_with',
    NotStartsWith: 'not_starts_with',
    EndsWith: 'ends_with',
    NotEndsWith: 'not_ends_with',
    Regex: 'regex',
    NotRegex: 'not_regex',
    Gt: 'gt',
    Gte: 'gte',
    Lt: 'lt',
    Lte: 'lte',
} as const

export interface FeatureFlagFilterPropertyGenericSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Property filter type. Set it on every property. Use `group` with `group_type_index` to filter on a group's properties.
     *
     * * `cohort` - cohort
     * * `person` - person
     * * `group` - group */
    type?: PropertyGroupTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Comparison value for the property filter. Supports strings, numbers, booleans, and arrays. */
    value: unknown
    /** Operator used to compare the property value.
     *
     * * `exact` - exact
     * * `is_not` - is_not
     * * `icontains` - icontains
     * * `not_icontains` - not_icontains
     * * `starts_with` - starts_with
     * * `not_starts_with` - not_starts_with
     * * `ends_with` - ends_with
     * * `not_ends_with` - not_ends_with
     * * `regex` - regex
     * * `not_regex` - not_regex
     * * `gt` - gt
     * * `gte` - gte
     * * `lt` - lt
     * * `lte` - lte */
    operator: FeatureFlagFilterPropertyGenericSchemaOperatorEnumApi
}

/**
 * * `is_set` - is_set
 * * `is_not_set` - is_not_set
 */
export type ExistenceOperatorEnumApi = (typeof ExistenceOperatorEnumApi)[keyof typeof ExistenceOperatorEnumApi]

export const ExistenceOperatorEnumApi = {
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
} as const

export interface FeatureFlagFilterPropertyExistsSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Property filter type. Set it on every property. Use `group` with `group_type_index` to filter on a group's properties.
     *
     * * `cohort` - cohort
     * * `person` - person
     * * `group` - group */
    type?: PropertyGroupTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Existence operator.
     *
     * * `is_set` - is_set
     * * `is_not_set` - is_not_set */
    operator: ExistenceOperatorEnumApi
    /** Optional value. Runtime behavior determines whether this is ignored. */
    value?: unknown
}

/**
 * * `is_date_exact` - is_date_exact
 * * `is_date_before` - is_date_before
 * * `is_date_after` - is_date_after
 */
export type DateOperatorEnumApi = (typeof DateOperatorEnumApi)[keyof typeof DateOperatorEnumApi]

export const DateOperatorEnumApi = {
    IsDateExact: 'is_date_exact',
    IsDateBefore: 'is_date_before',
    IsDateAfter: 'is_date_after',
} as const

export interface FeatureFlagFilterPropertyDateSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Property filter type. Set it on every property. Use `group` with `group_type_index` to filter on a group's properties.
     *
     * * `cohort` - cohort
     * * `person` - person
     * * `group` - group */
    type?: PropertyGroupTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Date comparison operator.
     *
     * * `is_date_exact` - is_date_exact
     * * `is_date_after` - is_date_after
     * * `is_date_before` - is_date_before */
    operator: DateOperatorEnumApi
    /** Date value in ISO format or relative date expression. */
    value: string
}

/**
 * * `semver_eq` - semver_eq
 * * `semver_neq` - semver_neq
 * * `semver_gt` - semver_gt
 * * `semver_gte` - semver_gte
 * * `semver_lt` - semver_lt
 * * `semver_lte` - semver_lte
 * * `semver_tilde` - semver_tilde
 * * `semver_caret` - semver_caret
 * * `semver_wildcard` - semver_wildcard
 */
export type SemverOperatorEnumApi = (typeof SemverOperatorEnumApi)[keyof typeof SemverOperatorEnumApi]

export const SemverOperatorEnumApi = {
    SemverEq: 'semver_eq',
    SemverNeq: 'semver_neq',
    SemverGt: 'semver_gt',
    SemverGte: 'semver_gte',
    SemverLt: 'semver_lt',
    SemverLte: 'semver_lte',
    SemverTilde: 'semver_tilde',
    SemverCaret: 'semver_caret',
    SemverWildcard: 'semver_wildcard',
} as const

export interface FeatureFlagFilterPropertySemverSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Property filter type. Set it on every property. Use `group` with `group_type_index` to filter on a group's properties.
     *
     * * `cohort` - cohort
     * * `person` - person
     * * `group` - group */
    type?: PropertyGroupTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Semantic version comparison operator.
     *
     * * `semver_eq` - semver_eq
     * * `semver_neq` - semver_neq
     * * `semver_gt` - semver_gt
     * * `semver_gte` - semver_gte
     * * `semver_lt` - semver_lt
     * * `semver_lte` - semver_lte
     * * `semver_tilde` - semver_tilde
     * * `semver_caret` - semver_caret
     * * `semver_wildcard` - semver_wildcard */
    operator: SemverOperatorEnumApi
    /** Semantic version string. */
    value: string
}

/**
 * * `icontains_multi` - icontains_multi
 * * `not_icontains_multi` - not_icontains_multi
 */
export type FeatureFlagFilterPropertyMultiContainsSchemaOperatorEnumApi =
    (typeof FeatureFlagFilterPropertyMultiContainsSchemaOperatorEnumApi)[keyof typeof FeatureFlagFilterPropertyMultiContainsSchemaOperatorEnumApi]

export const FeatureFlagFilterPropertyMultiContainsSchemaOperatorEnumApi = {
    IcontainsMulti: 'icontains_multi',
    NotIcontainsMulti: 'not_icontains_multi',
} as const

export interface FeatureFlagFilterPropertyMultiContainsSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Property filter type. Set it on every property. Use `group` with `group_type_index` to filter on a group's properties.
     *
     * * `cohort` - cohort
     * * `person` - person
     * * `group` - group */
    type?: PropertyGroupTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Multi-contains operator.
     *
     * * `icontains_multi` - icontains_multi
     * * `not_icontains_multi` - not_icontains_multi */
    operator: FeatureFlagFilterPropertyMultiContainsSchemaOperatorEnumApi
    /** List of strings to evaluate against. */
    value: string[]
}

/**
 * * `cohort` - cohort
 */
export type FeatureFlagFilterPropertyCohortInSchemaTypeEnumApi =
    (typeof FeatureFlagFilterPropertyCohortInSchemaTypeEnumApi)[keyof typeof FeatureFlagFilterPropertyCohortInSchemaTypeEnumApi]

export const FeatureFlagFilterPropertyCohortInSchemaTypeEnumApi = {
    Cohort: 'cohort',
} as const

/**
 * * `in` - in
 * * `not_in` - not_in
 */
export type FeatureFlagFilterPropertyCohortInSchemaOperatorEnumApi =
    (typeof FeatureFlagFilterPropertyCohortInSchemaOperatorEnumApi)[keyof typeof FeatureFlagFilterPropertyCohortInSchemaOperatorEnumApi]

export const FeatureFlagFilterPropertyCohortInSchemaOperatorEnumApi = {
    In: 'in',
    NotIn: 'not_in',
} as const

export interface FeatureFlagFilterPropertyCohortInSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Cohort property type required for in/not_in operators.
     *
     * * `cohort` - cohort */
    type: FeatureFlagFilterPropertyCohortInSchemaTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Membership operator for cohort properties.
     *
     * * `in` - in
     * * `not_in` - not_in */
    operator: FeatureFlagFilterPropertyCohortInSchemaOperatorEnumApi
    /** Cohort comparison value (single or list, depending on usage). */
    value: unknown
    /** Set to true in responses when the cohort is deleted or does not exist. The flag cannot evaluate this condition. Ignored on write. */
    cohort_deleted?: boolean
    /** Set to true in responses when no cohort with this id exists in the project, so it cannot be restored. `cohort_deleted` is also true. Absent for a soft-deleted cohort. Ignored on write. */
    cohort_missing?: boolean
}

/**
 * * `flag` - flag
 */
export type FeatureFlagFilterPropertyFlagEvaluatesSchemaTypeEnumApi =
    (typeof FeatureFlagFilterPropertyFlagEvaluatesSchemaTypeEnumApi)[keyof typeof FeatureFlagFilterPropertyFlagEvaluatesSchemaTypeEnumApi]

export const FeatureFlagFilterPropertyFlagEvaluatesSchemaTypeEnumApi = {
    Flag: 'flag',
} as const

/**
 * * `flag_evaluates_to` - flag_evaluates_to
 */
export type FeatureFlagFilterPropertyFlagEvaluatesSchemaOperatorEnumApi =
    (typeof FeatureFlagFilterPropertyFlagEvaluatesSchemaOperatorEnumApi)[keyof typeof FeatureFlagFilterPropertyFlagEvaluatesSchemaOperatorEnumApi]

export const FeatureFlagFilterPropertyFlagEvaluatesSchemaOperatorEnumApi = {
    FlagEvaluatesTo: 'flag_evaluates_to',
} as const

export interface FeatureFlagFilterPropertyFlagEvaluatesSchemaApi {
    /** Property key used in this feature flag condition. */
    key: string
    /** Flag property type required for flag dependency checks.
     *
     * * `flag` - flag */
    type: FeatureFlagFilterPropertyFlagEvaluatesSchemaTypeEnumApi
    /**
     * Resolved cohort name for cohort-type filters.
     * @nullable
     */
    cohort_name?: string | null
    /**
     * Group type index a `group` filter reads properties from. Defaults to the condition set's `aggregation_group_type_index`.
     * @nullable
     */
    group_type_index?: number | null
    /** Operator for feature flag dependency evaluation.
     *
     * * `flag_evaluates_to` - flag_evaluates_to */
    operator: FeatureFlagFilterPropertyFlagEvaluatesSchemaOperatorEnumApi
    /** Value to compare flag evaluation against. */
    value: unknown
}

export type FeatureFlagFilterPropertySchemaApi =
    | FeatureFlagFilterPropertyGenericSchemaApi
    | FeatureFlagFilterPropertyExistsSchemaApi
    | FeatureFlagFilterPropertyDateSchemaApi
    | FeatureFlagFilterPropertySemverSchemaApi
    | FeatureFlagFilterPropertyMultiContainsSchemaApi
    | FeatureFlagFilterPropertyCohortInSchemaApi
    | FeatureFlagFilterPropertyFlagEvaluatesSchemaApi

export interface FeatureFlagConditionGroupSchemaApi {
    /** Property conditions for this release condition group. */
    properties?: FeatureFlagFilterPropertySchemaApi[]
    /** Rollout percentage for this release condition group. */
    rollout_percentage?: number
    /**
     * Variant key override for multivariate flags.
     * @nullable
     */
    variant?: string | null
    /**
     * Group type index for this condition set. None means person-level aggregation.
     * @nullable
     */
    aggregation_group_type_index?: number | null
    /**
     * Display-only name for this release condition group. It does not affect evaluation.
     * @nullable
     */
    description?: string | null
}

export interface FeatureFlagMultivariateVariantSchemaApi {
    /** Unique key for this variant. */
    key: string
    /** Human-readable name for this variant. */
    name?: string
    /** Variant rollout percentage. */
    rollout_percentage: number
}

export interface FeatureFlagMultivariateSchemaApi {
    /** Variant definitions for multivariate feature flags. */
    variants: FeatureFlagMultivariateVariantSchemaApi[]
}

/**
 * Optional payload values keyed by variant key.
 */
export type FeatureFlagFiltersSchemaApiPayloads = { [key: string]: string }

export interface FeatureFlagFiltersSchemaApi {
    /** Release condition groups for the feature flag. */
    groups?: FeatureFlagConditionGroupSchemaApi[]
    /** Multivariate configuration for variant-based rollouts. */
    multivariate?: FeatureFlagMultivariateSchemaApi | null
    /**
     * Group type index for group-based feature flags.
     * @nullable
     */
    aggregation_group_type_index?: number | null
    /** Optional payload values keyed by variant key. */
    payloads?: FeatureFlagFiltersSchemaApiPayloads
    /**
     * Whether this flag has early access feature enrollment enabled. When true, the flag is evaluated against the person property $feature_enrollment/{flag_key}.
     * @nullable
     */
    feature_enrollment?: boolean | null
    /** When true, condition evaluation stops at the first matching condition set rather than continuing to evaluate subsequent groups. */
    early_exit?: boolean
}

export interface FeatureFlagCreateRequestSchemaApi {
    /**
     * IDs of the projects this flag replicates to, at most 50. Each one must receive flags from this project. The name, the key, the variants and the parts in replicated_parts replicate. On/off and rollout percentages stay per project, a new replica starts off, and a new condition arrives in a replica at 0%. Send the full list: a project left out stops receiving changes, and its replica becomes a normal flag.
     * @maxItems 50
     */
    replicate_to?: number[]
    /** The parts of this flag that its replicas keep in sync: conditions (the release conditions) and payloads. A part left out arrives only when the sync creates a replica, and after that each project keeps its own. A variant that is new to a replica still brings its payload. Defaults to every part when the flag starts replicating, and to the parts it keeps in sync after that. */
    replicated_parts?: FeatureFlagReplicatedPartEnumApi[]
    /** Confirm that a flag with the same key in a project in replicate_to becomes a replica. It keeps its on/off state, and only its conditions identical to this flag's keep their rollout. */
    take_over_existing_flags?: boolean
    /**
     * Only for a flag that replicates: one ID per release condition, in the order of filters.groups, so each project keeps its rollout of a condition after an edit. Send the IDs you read, and null for a new condition. Without them, a save may change only one condition at a time.
     * @nullable
     */
    condition_ids?: (string | null)[] | null
    /** Feature flag key. */
    key?: string
    /** Feature flag description (stored in the `name` field for backwards compatibility). */
    name?: string
    /** Feature flag targeting configuration. */
    filters?: FeatureFlagFiltersSchemaApi
    /** Whether the feature flag is active. */
    active?: boolean
    /** Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`). */
    archived?: boolean
    /** Organizational tags for this feature flag. */
    tags?: string[]
    /** Evaluation contexts that control where this flag evaluates at runtime. */
    evaluation_contexts?: string[]
    /**
     * Whether this flag is a remote configuration flag that delivers a payload rather than gating a feature.
     * @nullable
     */
    is_remote_configuration?: boolean | null
    /**
     * Whether to persist a user's flag value across the anonymous-to-identified transition (the 'persist across authentication steps' option). Incompatible with device_id bucketing.
     * @nullable
     */
    ensure_experience_continuity?: boolean | null
    /** Where this flag is allowed to evaluate: 'server' (server-side SDKs only), 'client' (client-side SDKs only), or 'all' (both). Defaults to 'all'.
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi | null
    /** Identifier used to bucket users into rollout percentages and variants: 'distinct_id' (user ID, the default) or 'device_id'. Using 'device_id' is incompatible with ensure_experience_continuity=True.
     *
     * * `distinct_id` - User ID (default)
     * * `device_id` - Device ID */
    bucketing_identifier?: BucketingIdentifierEnumApi | null
}

/**
 * * `errors` - Errors or bugs
 * * `metrics` - Metrics got worse
 * * `planned` - It was planned
 * * `wrong_configuration` - Wrong configuration
 * * `other` - Other
 */
export type RollbackReasonEnumApi = (typeof RollbackReasonEnumApi)[keyof typeof RollbackReasonEnumApi]

export const RollbackReasonEnumApi = {
    Errors: 'errors',
    Metrics: 'metrics',
    Planned: 'planned',
    WrongConfiguration: 'wrong_configuration',
    Other: 'other',
} as const

export interface PatchedFeatureFlagPartialUpdateRequestSchemaApi {
    /** When true, the edit lowers the flag's exposure, and the request sends no `rollback_reason`, the flag is not saved and the response is a 409 with the code `rollback_reason_required`. Send the edit again without this field to save it, with or without a `rollback_reason`. Ignored for an edit that needs approval and for a config version 2 flag. */
    ask_rollback_reason?: boolean
    /** Why this edit lowers the flag's exposure, for example a rollback after errors. Stored on the activity log entry of the edit. Not stored for an edit that needs approval or for a config version 2 flag.
     *
     * * `errors` - Errors or bugs
     * * `metrics` - Metrics got worse
     * * `planned` - It was planned
     * * `wrong_configuration` - Wrong configuration
     * * `other` - Other */
    rollback_reason?: RollbackReasonEnumApi | null
    /**
     * A free-text note for `rollback_reason`. Requires `rollback_reason`.
     * @maxLength 1000
     * @nullable
     */
    rollback_reason_note?: string | null
    /**
     * IDs of the projects this flag replicates to, at most 50. Each one must receive flags from this project. The name, the key, the variants and the parts in replicated_parts replicate. On/off and rollout percentages stay per project, a new replica starts off, and a new condition arrives in a replica at 0%. Send the full list: a project left out stops receiving changes, and its replica becomes a normal flag.
     * @maxItems 50
     */
    replicate_to?: number[]
    /** The parts of this flag that its replicas keep in sync: conditions (the release conditions) and payloads. A part left out arrives only when the sync creates a replica, and after that each project keeps its own. A variant that is new to a replica still brings its payload. Defaults to every part when the flag starts replicating, and to the parts it keeps in sync after that. */
    replicated_parts?: FeatureFlagReplicatedPartEnumApi[]
    /** Confirm that a flag with the same key in a project in replicate_to becomes a replica. It keeps its on/off state, and only its conditions identical to this flag's keep their rollout. */
    take_over_existing_flags?: boolean
    /**
     * Only for a flag that replicates: one ID per release condition, in the order of filters.groups, so each project keeps its rollout of a condition after an edit. Send the IDs you read, and null for a new condition. Without them, a save may change only one condition at a time.
     * @nullable
     */
    condition_ids?: (string | null)[] | null
    /** Feature flag key. */
    key?: string
    /** Feature flag description (stored in the `name` field for backwards compatibility). */
    name?: string
    /** Feature flag targeting configuration. */
    filters?: FeatureFlagFiltersSchemaApi
    /** Whether the feature flag is active. */
    active?: boolean
    /** Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`). */
    archived?: boolean
    /** Organizational tags for this feature flag. */
    tags?: string[]
    /** Evaluation contexts that control where this flag evaluates at runtime. */
    evaluation_contexts?: string[]
    /**
     * Whether this flag is a remote configuration flag that delivers a payload rather than gating a feature.
     * @nullable
     */
    is_remote_configuration?: boolean | null
    /**
     * Whether to persist a user's flag value across the anonymous-to-identified transition (the 'persist across authentication steps' option). Incompatible with device_id bucketing.
     * @nullable
     */
    ensure_experience_continuity?: boolean | null
    /** Where this flag is allowed to evaluate: 'server' (server-side SDKs only), 'client' (client-side SDKs only), or 'all' (both). Defaults to 'all'.
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi | null
    /** Identifier used to bucket users into rollout percentages and variants: 'distinct_id' (user ID, the default) or 'device_id'. Using 'device_id' is incompatible with ensure_experience_continuity=True.
     *
     * * `distinct_id` - User ID (default)
     * * `device_id` - Device ID */
    bucketing_identifier?: BucketingIdentifierEnumApi | null
    /**
     * The `version` from your most recent read of this flag. Required when the flag's `filters.version` is 2: the update is then refused with 409 if anyone else changed the flag after that version. Other flags do not check it.
     * @minimum 0
     */
    version?: number
}

export interface ChangeApi {
    readonly type: string
    readonly action: string
    readonly field: string
    readonly before: unknown
    readonly after: unknown
}

export interface MergeApi {
    readonly type: string
    readonly source: unknown
    readonly target: unknown
}

export interface TriggerApi {
    readonly job_type: string
    readonly job_id: string
    readonly payload: unknown
}

export interface DetailApi {
    readonly id: string
    changes?: ChangeApi[]
    merge?: MergeApi
    trigger?: TriggerApi
    readonly name: string
    readonly short_id: string
    readonly type: string
}

/**
 * @nullable
 */
export type ActivityLogEntryApiUser = { [key: string]: unknown } | null

export interface ActivityLogEntryApi {
    readonly id: string
    /** @nullable */
    readonly user: ActivityLogEntryApiUser
    readonly activity: string
    readonly scope: string
    readonly item_id: string
    detail?: DetailApi
    readonly created_at: string
    /** Whether the activity was performed by the system rather than a user. */
    readonly is_system: boolean
    /** Whether the acting user was being impersonated by PostHog staff. */
    readonly was_impersonated: boolean
    /**
     * API client that triggered the activity. Self-reported through the x-posthog-client request header (e.g. 'mcp'), or 'scout:<skill_name>' when a scout run made the change, which the server derives from the run's own token. Null for requests that did neither.
     * @nullable
     */
    readonly client: string | null
}

/**
 * Response shape for paginated activity log endpoints.
 */
export interface ActivityLogPaginatedResponseApi {
    results: ActivityLogEntryApi[]
    /** @nullable */
    next: string | null
    /** @nullable */
    previous: string | null
    total_count: number
}

export interface FeatureFlagCodeAnalysisStartApi {
    /**
     * GitHub repository to analyze, as `organization/repository`. It must be connected to the project's GitHub integration. Omit it to use the repository the last analysis used, the environment's default flag cleanup repository, or the only connected repository.
     * @maxLength 255
     * @nullable
     */
    repository?: string | null
}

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

export interface FeatureFlagCodeBranchApi {
    /** What the flag evaluates to on this branch: "enabled", "disabled", or a variant key. "all" when the same code runs for every outcome and only the flag value passed to it differs. */
    variant: string
    /** First line of the branch body, 1-based. */
    start_line: number
    /** Last line of the branch body, 1-based and inclusive. */
    end_line: number
    /** The branch body as it appears in the file. Empty when the outcome runs no code. */
    snippet: string
}

export interface FeatureFlagCodeReferenceApi {
    /** Path of the file from the repository root. */
    file: string
    /** Line where the flag value decides which code runs (the if, ternary, switch, or call it is passed to), 1-based. */
    check_line: number
    /** SDK call or wrapper that reads the flag, for example `isFeatureEnabled`. */
    method: string
    /** One sentence on what changes when the flag turns on at this check. */
    summary: string
    /** The code that runs for each outcome of the flag. */
    branches: FeatureFlagCodeBranchApi[]
}

export interface FeatureFlagCodeAnalysisResultApi {
    /** Repository that was analyzed, as `organization/repository`. */
    repository: string
    /** Commit the analysis read. */
    commit_sha: string
    /** Every place the flag is checked. Empty when the repository has no references. */
    references: FeatureFlagCodeReferenceApi[]
    /** Caveats from the analysis, such as keys built at runtime or ambiguous checks. */
    notes: string
}

/**
 * * `analysis_not_ready` - Analysis not ready
 * * `no_references` - No references
 * * `not_stale` - Not stale
 * * `unsupported_config` - Unsupported configuration
 */
export type CodeCleanupUnavailableReasonEnumApi =
    (typeof CodeCleanupUnavailableReasonEnumApi)[keyof typeof CodeCleanupUnavailableReasonEnumApi]

export const CodeCleanupUnavailableReasonEnumApi = {
    AnalysisNotReady: 'analysis_not_ready',
    NoReferences: 'no_references',
    NotStale: 'not_stale',
    UnsupportedConfig: 'unsupported_config',
} as const

export interface FeatureFlagCodeCleanupRunApi {
    /** ID of the task that opens the cleanup pull request. */
    task_id: string
    /** Status of the cleanup run.
     *
     * * `not_started` - Not Started
     * * `queued` - Queued
     * * `in_progress` - In Progress
     * * `completed` - Completed
     * * `failed` - Failed
     * * `cancelled` - Cancelled */
    run_status: TaskRunStatusEnumApi
    /** Whether the run has finished, successfully or not. Stop polling once true. */
    is_terminal: boolean
    /**
     * The draft pull request the run opened. Null while it runs, or when it found no code to remove.
     * @nullable
     */
    pr_url: string | null
    /**
     * Why the run failed, when it failed.
     * @nullable
     */
    error_message: string | null
    /** Whether the requesting user can open the task. Hide the task link from everyone else. */
    can_view_task: boolean
}

export interface FeatureFlagCodeCleanupApi {
    /** Why a cleanup pull request can't be opened, or null when it can: `analysis_not_ready` (the analysis has no result yet), `no_references` (the analysis found no checks to remove), `not_stale` (the flag is still in use), or `unsupported_config` (the flag's configuration can't be read safely).
     *
     * * `analysis_not_ready` - Analysis not ready
     * * `no_references` - No references
     * * `not_stale` - Not stale
     * * `unsupported_config` - Unsupported configuration */
    unavailable_reason: CodeCleanupUnavailableReasonEnumApi | null
    /**
     * The outcome every user gets today, whose code the cleanup keeps by default: `enabled`, `disabled`, or a variant key. Null when users get different outcomes, so the caller must choose one.
     * @nullable
     */
    suggested_outcome: string | null
    /** Outcomes whose code the cleanup can keep. */
    outcome_options: string[]
    /** Whether `open_cleanup_pr` accepts a request now. False when `unavailable_reason` is set, or while a cleanup run is still opening its pull request. A finished run doesn't block a new request. */
    can_request: boolean
    /** The flag's latest cleanup run, or null when none was requested. */
    run: FeatureFlagCodeCleanupRunApi | null
}

export interface FeatureFlagCodeAnalysisApi {
    /** ID of the task that runs the analysis. */
    task_id: string
    /** Repository the analysis reads, as `organization/repository`. */
    repository: string
    /** When the analysis was requested. */
    created_at: string
    /** Status of the analysis run. A finished run with output in an unexpected shape is reported as failed.
     *
     * * `not_started` - Not Started
     * * `queued` - Queued
     * * `in_progress` - In Progress
     * * `completed` - Completed
     * * `failed` - Failed
     * * `cancelled` - Cancelled */
    run_status: TaskRunStatusEnumApi
    /** Whether the run has finished, successfully or not. Stop polling once true. */
    is_terminal: boolean
    /**
     * Why the run failed, when it failed.
     * @nullable
     */
    error_message: string | null
    /** Whether the requesting user can open the task. Hide the task link from everyone else. */
    can_view_task: boolean
    /** The flag's code paths, once the run completes. */
    result: FeatureFlagCodeAnalysisResultApi | null
    /** Whether a draft pull request that removes the flag's checks can be opened, and its latest run. */
    cleanup: FeatureFlagCodeCleanupApi
}

/**
 * The body every DRF exception on these actions renders as.
 *
 * `ErrorResponseSerializer` declares a single `error` key, which no response on this viewset
 * produces: the project exception handler renders this envelope instead. Declaring the wrong
 * shape reaches the generated clients and the MCP tools, where an agent reads a key that is
 * never there.
 */
export interface FlagActionErrorApi {
    /** Error class, for example `validation_error`. */
    type: string
    /** Machine-readable reason, for example `invalid_input`. */
    code: string
    /** Human-readable description of what was refused. */
    detail: string
    /**
     * Request field the error belongs to, or null when it belongs to no single field.
     * @nullable
     */
    attr: string | null
}

/**
 * The 400 body a soft-deleted flag produces, which differs from every other error here.
 *
 * Built as a plain response rather than raised, so it carries neither the `type` nor the
 * `attr` the exception handler's envelope has.
 */
export interface FlagDeletedRejectionApi {
    /** Always `false`. */
    success: boolean
    /** Human-readable reason, naming the restore the caller has to do before retrying. */
    error: string
}

/**
 * The 400 body a change matching several approval policies produces.
 *
 * Raised through the approvals mixin rather than the exception handler, so it carries the
 * policies that matched instead of the `type`/`attr` envelope.
 */
export interface FlagPolicyConflictApi {
    /** Always `policy_conflict`. */
    code: string
    /** Human-readable reason the change could not be gated. */
    error: string
    /** The approval policies that matched this change. */
    conflicting_policies: unknown
    /** How to split the change so each policy applies on its own. */
    guidance: string
}

export type FeatureFlagActionBadRequestApi = FlagActionErrorApi | FlagDeletedRejectionApi | FlagPolicyConflictApi

/**
 * The 409 body an approval policy produces, which differs from every other error here.
 *
 * Raised through the approvals mixin rather than the exception handler, so it carries the
 * change request it opened instead of the `type`/`attr` envelope.
 */
export interface FlagApprovalConflictApi {
    /** `approval_required` when this call opened the change request, `change_request_pending` when one was already open for the same action. */
    code: string
    /** Always `approval_required`. */
    status: string
    /** Human-readable description of the policy that gated the change. */
    detail: string
    /** Same text as `detail`. */
    message: string
    /** Resource the change request targets, `feature_flag` here. */
    resource_type: string
    /** Id of the flag the change request targets. */
    resource_id: string
    /** Id of the change request that was opened. */
    change_request_id: string
    /** The change request that was opened, serialized in full. */
    change_request: unknown
    /** Who can approve the change request. */
    required_approvers: unknown
}

/**
 * * `explicit` - Explicit
 * * `previous_analysis` - Previous analysis
 * * `team_default` - Team default
 * * `single_repo` - Single repository
 * * `ambiguous` - Ambiguous
 * * `no_integration` - No integration
 */
export type CodeAnalysisRepositorySourceEnumApi =
    (typeof CodeAnalysisRepositorySourceEnumApi)[keyof typeof CodeAnalysisRepositorySourceEnumApi]

export const CodeAnalysisRepositorySourceEnumApi = {
    Explicit: 'explicit',
    PreviousAnalysis: 'previous_analysis',
    TeamDefault: 'team_default',
    SingleRepo: 'single_repo',
    Ambiguous: 'ambiguous',
    NoIntegration: 'no_integration',
} as const

export interface FeatureFlagCodeAnalysisTargetApi {
    /**
     * Repository the analysis would read, or null when none can be chosen without asking.
     * @nullable
     */
    repository: string | null
    /** How the repository was chosen: `explicit` (the requested one), `previous_analysis` (the one the last analysis of this flag used), `team_default` (the environment's default flag cleanup repository), `single_repo` (the only connected repository), `ambiguous` (several connected repositories and none chosen, so pass one), or `no_integration` (no GitHub integration or no connected repositories).
     *
     * * `explicit` - Explicit
     * * `previous_analysis` - Previous analysis
     * * `team_default` - Team default
     * * `single_repo` - Single repository
     * * `ambiguous` - Ambiguous
     * * `no_integration` - No integration */
    source: CodeAnalysisRepositorySourceEnumApi
    /** Repositories connected to the project's GitHub integration. */
    candidates: string[]
}

export type PropertyGroupOperatorEnumApi =
    (typeof PropertyGroupOperatorEnumApi)[keyof typeof PropertyGroupOperatorEnumApi]

export const PropertyGroupOperatorEnumApi = {
    And: 'AND',
    Or: 'OR',
} as const

export type EventPropFilterTypeEnumApi = (typeof EventPropFilterTypeEnumApi)[keyof typeof EventPropFilterTypeEnumApi]

export const EventPropFilterTypeEnumApi = {
    Event: 'event',
    Element: 'element',
} as const

export interface EventPropFilterApi {
    type: EventPropFilterTypeEnumApi
    key: string
    value: unknown
    operator?: string | null
}

export interface HogQLFilterApi {
    type: 'hogql'
    key: string
    value?: unknown
}

export interface BehavioralFilterApi {
    bytecode?: unknown[] | null
    bytecode_error?: string | null
    conditionHash?: string | null
    type: 'behavioral'
    key: string | number
    value: string
    event_type: string
    time_value?: number | null
    time_interval?: string | null
    negation?: boolean
    operator?: string | null
    operator_value?: number | null
    seq_time_interval?: string | null
    seq_time_value?: number | null
    seq_event?: string | number | null
    seq_event_type?: string | null
    total_periods?: number | null
    min_periods?: number | null
    event_filters?: (EventPropFilterApi | HogQLFilterApi)[] | null
    explicit_datetime?: string | null
    explicit_datetime_to?: string | null
}

export interface CohortFilterApi {
    bytecode?: unknown[] | null
    bytecode_error?: string | null
    conditionHash?: string | null
    type: 'cohort'
    key: 'id'
    value: number
    negation?: boolean
}

export interface PersonFilterApi {
    operator?: string | null
    value?: unknown
    bytecode?: unknown[] | null
    bytecode_error?: string | null
    conditionHash?: string | null
    type: 'person'
    key: string
    negation?: boolean
}

/**
 * Filter on a top-level persons-table column (e.g. created_at) rather than the
 * properties JSON. The matching key must be one of PERSON_METADATA_FIELDS.
 */
export interface PersonMetadataFilterApi {
    operator?: string | null
    value?: unknown
    bytecode?: unknown[] | null
    bytecode_error?: string | null
    conditionHash?: string | null
    type: 'person_metadata'
    key: string
    negation?: boolean
}

/**
 * AND/OR group containing cohort filters. Named to avoid collision with analytics Group model.
 */
export interface CohortFilterGroupApi {
    type: PropertyGroupOperatorEnumApi
    values: (BehavioralFilterApi | CohortFilterApi | PersonFilterApi | PersonMetadataFilterApi | CohortFilterGroupApi)[]
}

export interface CohortFiltersApi {
    properties: CohortFilterGroupApi
    filterTestAccounts?: boolean | null
}

/**
 * * `static` - static
 * * `person_property` - person_property
 * * `behavioral` - behavioral
 * * `realtime` - realtime
 * * `analytical` - analytical
 */
export type CohortTypeEnumApi = (typeof CohortTypeEnumApi)[keyof typeof CohortTypeEnumApi]

export const CohortTypeEnumApi = {
    Static: 'static',
    PersonProperty: 'person_property',
    Behavioral: 'behavioral',
    Realtime: 'realtime',
    Analytical: 'analytical',
} as const

export interface CohortConditionTypeFlagsApi {
    /** The filters include a person property or person_metadata condition. */
    person_properties: boolean
    /** The filters include a behavioral condition that is not lifecycle-style (e.g. performed_event, performed_event_multiple, performed_event_sequence, or their negations). */
    behavioral: boolean
    /** The filters include a lifecycle-style behavioral condition (first-seen/regularly/stopped/restarted performing an event). */
    lifecycle: boolean
    /** The filters include a nested reference to another cohort. */
    cohorts: boolean
}

/**
 * * `static` - Static
 * * `person_properties` - Person properties
 * * `daily` - Daily
 * * `off` - Off
 * * `building` - Building
 * * `rebuilding` - Rebuilding
 * * `ready` - Ready
 * * `needs_attention` - Needs attention
 */
export type CohortRealtimeStateEnumApi = (typeof CohortRealtimeStateEnumApi)[keyof typeof CohortRealtimeStateEnumApi]

export const CohortRealtimeStateEnumApi = {
    Static: 'static',
    PersonProperties: 'person_properties',
    Daily: 'daily',
    Off: 'off',
    Building: 'building',
    Rebuilding: 'rebuilding',
    Ready: 'ready',
    NeedsAttention: 'needs_attention',
} as const

/**
 * * `waiting` - Waiting
 * * `scanning` - Scanning
 * * `checking` - Checking
 */
export type CohortHistoryBuildPhaseEnumApi =
    (typeof CohortHistoryBuildPhaseEnumApi)[keyof typeof CohortHistoryBuildPhaseEnumApi]

export const CohortHistoryBuildPhaseEnumApi = {
    Waiting: 'waiting',
    Scanning: 'scanning',
    Checking: 'checking',
} as const

export interface CohortHistoryBuildApi {
    /** What the build is doing now: `waiting` to start, `scanning` past events, or `checking` the membership it produced. A build that is queued but has not started reports `waiting` too.
     *
     * * `waiting` - Waiting
     * * `scanning` - Scanning
     * * `checking` - Checking */
    phase: CohortHistoryBuildPhaseEnumApi
    /**
     * How much of the event history has been scanned, 0 to 100. Null outside the `scanning` phase, and while the scan is still being planned.
     * @nullable
     */
    percent_complete: number | null
    /**
     * When this build last made progress. Null while it is still queued.
     * @nullable
     */
    updated_at: string | null
}

/**
 * * `history_over_limit` - History over limit
 * * `too_large_to_build` - Too large to build
 * * `unsupported_criteria` - Unsupported criteria
 * * `action_criteria` - Action criteria
 * * `includes_non_realtime_cohort` - Includes a cohort that is not realtime
 * * `members_over_limit` - Members over limit
 * * `test_account_filter` - Test account filter
 * * `unsupported_time_range` - Unsupported time range
 * * `negated_criteria` - Negated criteria
 */
export type CohortRealtimeUnavailableReasonEnumApi =
    (typeof CohortRealtimeUnavailableReasonEnumApi)[keyof typeof CohortRealtimeUnavailableReasonEnumApi]

export const CohortRealtimeUnavailableReasonEnumApi = {
    HistoryOverLimit: 'history_over_limit',
    TooLargeToBuild: 'too_large_to_build',
    UnsupportedCriteria: 'unsupported_criteria',
    ActionCriteria: 'action_criteria',
    IncludesNonRealtimeCohort: 'includes_non_realtime_cohort',
    MembersOverLimit: 'members_over_limit',
    TestAccountFilter: 'test_account_filter',
    UnsupportedTimeRange: 'unsupported_time_range',
    NegatedCriteria: 'negated_criteria',
} as const

export interface CohortRealtimeReadinessApi {
    /** Whether feature flags can target this cohort now. `ready`: they can, and they see membership changes within about a minute. `building` / `rebuilding`: PostHog is preparing the cohort from past events, and flags cannot target it yet. `needs_attention`: the cohort qualifies but nothing is preparing it. `off`: the cohort qualifies and real-time is off for it, so feature flags cannot target it until it is turned on. When `reason` is set, it can't be turned on, and `reason` says why. `daily`: the cohort can't be real-time, so its membership only comes from the once-a-day calculation. See `reason`. `person_properties`: it matches on person properties, which flags read directly, so they can always target it. `static`: it is a fixed list of people.
     *
     * * `static` - Static
     * * `person_properties` - Person properties
     * * `daily` - Daily
     * * `off` - Off
     * * `building` - Building
     * * `rebuilding` - Rebuilding
     * * `ready` - Ready
     * * `needs_attention` - Needs attention */
    state: CohortRealtimeStateEnumApi
    /**
     * When the cohort became targetable by feature flags. Null unless the state is `ready`.
     * @nullable
     */
    ready_at: string | null
    /** The build preparing the cohort. Null unless the state is `building` or `rebuilding`. */
    build: CohortHistoryBuildApi | null
    /** Why feature flags can't target the cohort. On a `daily` cohort, the first of these that keeps it off real-time: `unsupported_criteria`, one of its criteria can't be matched in real time, such as a sequence of events or a lifecycle criterion. `action_criteria`, one of its criteria matches on an action. `includes_non_realtime_cohort`, it includes a cohort that was not real-time when it was last saved. `history_over_limit`, its criteria look back further than real-time cohorts can. `members_over_limit`, it matches more people than a real-time cohort can hold. `test_account_filter`, it filters out internal and test users. On an `off` cohort, the first of these that keeps it from being turned on: `unsupported_time_range`, one of its event criteria uses a time range real-time cohorts don't support. `negated_criteria`, some people match it only through negated criteria, such as did not complete an event. `history_over_limit`, its criteria look back further than the project's plan allows. On a `needs_attention` cohort, why nothing can prepare it: `too_large_to_build`, the events in its criteria happen too often for PostHog to prepare it automatically. `unsupported_time_range`, one of its event criteria uses a time range real-time cohorts don't support, so PostHog can't prepare it. `negated_criteria`, some people match it only through negated criteria, so PostHog can't prepare it. Null in every other case, including a `daily` cohort whose stored criteria don't show why.
     *
     * * `history_over_limit` - History over limit
     * * `too_large_to_build` - Too large to build
     * * `unsupported_criteria` - Unsupported criteria
     * * `action_criteria` - Action criteria
     * * `includes_non_realtime_cohort` - Includes a cohort that is not realtime
     * * `members_over_limit` - Members over limit
     * * `test_account_filter` - Test account filter
     * * `unsupported_time_range` - Unsupported time range
     * * `negated_criteria` - Negated criteria */
    reason: CohortRealtimeUnavailableReasonEnumApi | null
    /**
     * The most days real-time cohort criteria can look back on the project's plan. Null unless the reason is `history_over_limit`.
     * @nullable
     */
    history_limit_days: number | null
}

export type SearchMatchTypeEnumApi = (typeof SearchMatchTypeEnumApi)[keyof typeof SearchMatchTypeEnumApi]

export const SearchMatchTypeEnumApi = {
    Exact: 'exact',
    Similar: 'similar',
} as const

export interface CohortApi {
    readonly id: number
    /**
     * @maxLength 400
     * @nullable
     */
    name?: string | null
    /** @maxLength 1000 */
    description?: string
    groups?: unknown
    deleted?: boolean
    filters?: CohortFiltersApi | null
    query?: unknown
    /** @nullable */
    readonly version: number | null
    /** @nullable */
    readonly pending_version: number | null
    readonly is_calculating: boolean
    readonly created_by: UserBasicApi
    /** @nullable */
    readonly created_at: string | null
    /** @nullable */
    readonly last_calculation: string | null
    /** @nullable */
    readonly last_backfill_person_properties_at: string | null
    readonly errors_calculating: number
    /** @nullable */
    readonly last_error_message: string | null
    /** @nullable */
    readonly count: number | null
    /**
     * Number of IDs supplied by the most recent static cohort import. Null if the cohort was never populated from a list of IDs.
     * @nullable
     */
    readonly last_import_total_count: number | null
    /**
     * How many of the IDs in the most recent static cohort import matched no person, and so were not added to the cohort.
     * @nullable
     */
    readonly last_import_unmatched_count: number | null
    is_static?: boolean
    /** Type of cohort based on filter complexity
     *
     * * `static` - static
     * * `person_property` - person_property
     * * `behavioral` - behavioral
     * * `realtime` - realtime
     * * `analytical` - analytical */
    cohort_type?: CohortTypeEnumApi | BlankEnumApi | null
    /** Flags describing which kinds of conditions the cohort's filters contain. Null when the cohort has no filters to classify. */
    readonly condition_type: CohortConditionTypeFlagsApi | null
    /** Whether feature flags can target this cohort, and the progress of the build that gets it there. Null outside the real-time cohort flag targeting rollout, on projects the realtime pipeline does not cover, and for cohorts that match on neither events nor person properties, which nothing in the flag API decides on. */
    readonly realtime: CohortRealtimeReadinessApi | null
    /** Whether real-time is on for this cohort, so PostHog keeps its membership current for feature flags and workflows. Send true when you create a cohort to turn real-time on for it. It stays false when the project has no real-time cohorts or the cohort's criteria can't be real-time. For an existing cohort, use the `realtime` endpoint to turn it on or off. */
    realtime_enabled?: boolean
    readonly experiment_set: readonly number[]
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`. */
    readonly search_match_type: SearchMatchTypeEnumApi | null
    _create_in_folder?: string
    /**
     * Person UUIDs to add to a new static cohort.
     * @maxItems 1000
     */
    _create_static_person_ids?: string[]
}

export interface CreateStaticCohortForFlagResponseApi {
    /** The new static cohort. It fills with the people the flag matches in the background, so is_calculating is usually still true in this response. */
    readonly cohort: CohortApi
}

export interface DependentFlagApi {
    /** Feature flag ID */
    id: number
    /** Feature flag key */
    key: string
    /** Feature flag name */
    name: string
}

export interface FeatureFlagSetActiveRequestApi {
    /**
     * The `version` from your most recent read of this flag. Required when the flag's `filters.version` is 2, optional otherwise. When sent, the change is refused with 409 if anyone else changed the flag after that version. Null is the same as leaving it out.
     * @minimum 0
     * @nullable
     */
    version?: number | null
}

export type FeatureFlagActionConflictApi = FlagActionErrorApi | FlagApprovalConflictApi

export interface FeatureFlagCodeCleanupStartApi {
    /**
     * Outcome whose code to keep: `enabled`, `disabled`, or a variant key from `cleanup.outcome_options`. Omit it to keep `cleanup.suggested_outcome`.
     * @maxLength 400
     * @nullable
     */
    keep_outcome?: string | null
}

/**
 * Release conditions, variants and payloads.
 */
export type FeatureFlagReplicationPreviewExistingApiFilters = { [key: string]: unknown }

export interface FeatureFlagReplicationPreviewExistingApi {
    /** Description of the flag. */
    name: string
    /** Release conditions, variants and payloads. */
    filters: FeatureFlagReplicationPreviewExistingApiFilters
    /** ID of the flag with the same key in that project. */
    id: number
    /** Whether that flag is on. Replication keeps it as it is. */
    active: boolean
}

/**
 * Release conditions, variants and payloads.
 */
export type FeatureFlagReplicationPreviewFlagApiFilters = { [key: string]: unknown }

export interface FeatureFlagReplicationPreviewFlagApi {
    /** Description of the flag. */
    name: string
    /** Release conditions, variants and payloads. */
    filters: FeatureFlagReplicationPreviewFlagApiFilters
}

export interface FeatureFlagReplicationPreviewApi {
    /** ID of the project. */
    project_id: number
    /** The flag with the same key in that project now, or null when there is none. */
    existing_flag: FeatureFlagReplicationPreviewExistingApi | null
    /** The flag in that project after the replication. Its conditions keep that project's rollout. */
    replicated: FeatureFlagReplicationPreviewFlagApi
    /** Why the existing flag can't become a replica, if it can't. */
    blockers: string[]
}

export interface FeatureFlagRollOutToEveryoneRequestApi {
    /**
     * The `version` from your most recent read of this flag. The change is refused with 409 if anyone else changed the flag after that version. A flag written before versioning reads as `null`; send that back unchanged and it is read as 0, so the value a read returns is always one this accepts.
     * @minimum 0
     * @nullable
     */
    version: number | null
    /**
     * The variant every user gets. Required for a multivariate flag and rejected for any other flag, because a release condition decides who the flag serves and not which variant they get.
     * @nullable
     */
    variant_key?: string | null
}

export interface FeatureFlagSetReleaseConditionRolloutRequestApi {
    /**
     * Zero-based position of the release condition in `filters.groups`, counted from the read that produced `version`.
     * @minimum 0
     */
    condition_index: number
    /**
     * Percentage of the users matching that condition who are served the flag, 0 through 100. On a multivariate flag this is how many matching users get a variant at all, not how the variants are split between them. Fractional percentages such as 0.5 are accepted, the same as a write that sends `filters`.
     * @minimum 0
     * @maximum 100
     */
    rollout_percentage: number
    /**
     * The `version` from your most recent read of this flag. The change is refused with 409 if anyone else changed the flag after that version. A flag written before versioning reads as `null`; send that back unchanged and it is read as 0, so the value a read returns is always one this accepts.
     * @minimum 0
     * @nullable
     */
    version: number | null
}

export interface FeatureFlagRolloutSummaryApi {
    /** True if the flag is effectively rolled out to everyone, independent of recent evaluation. For boolean flags this means at least one release condition targets 100% with no property filters, or there are no release conditions. For multivariate flags it means every release condition a user can reach, up to the first one at 100% with no property filters, serves the same variant. In a flag of either type that mixes person and group aggregation, only a person-level condition counts as that 100% condition. This is the signal for 'fully rolled out' / GA, unlike `status`, which only reflects recent evaluation. */
    effectively_full_rollout: boolean
    /** True if any release condition has property filters, i.e. the flag is conditionally targeted rather than a blanket rollout. This says nothing about which condition produced `max_rollout_percentage`: the two fields are computed independently over the whole condition list. */
    has_targeting_conditions: boolean
    /**
     * Highest rollout percentage (0-100) across the flag's release conditions, treating a missing percentage as 100. Null when the flag has no release conditions. The maximum can come from an untargeted condition even when `has_targeting_conditions` is true, so it cannot be attributed to a targeted condition or read as a share of a targeted segment.
     * @nullable
     */
    max_rollout_percentage: number | null
    /** True if the flag serves multiple variants (has a multivariate variant set). */
    is_multivariate: boolean
}

export interface FeatureFlagStatusResponseApi {
    /** Staleness classification: active, stale, archived, deleted, or unknown. This is not the serving state, and this response carries no serving-state field: read the `active` field of the flag itself from the list or retrieve endpoint. A disabled flag that is not archived or deleted reports 'active', because disabled flags are not evaluated for staleness. 'active' also does NOT mean the flag is fully rolled out. Use the `rollout` object to determine rollout completeness. */
    status: string
    /** Human-readable explanation of the status */
    reason: string
    /** True when `reason` already describes the flag's rollout, which happens when the status was reached from the configuration rather than from evaluation data. A caller that narrates the rollout separately should stay quiet rather than repeat it. */
    reason_states_rollout: boolean
    /** Summary of the flag's rollout configuration, for determining whether it is fully rolled out. */
    rollout: FeatureFlagRolloutSummaryApi
}

export interface FeatureFlagTestEvaluationRequestApi {
    /** User distinct ID to test against (mutually exclusive with person_id) */
    distinct_id?: string
    /** Person ID to test against (mutually exclusive with distinct_id) */
    person_id?: string
    /**
     * Optional point-in-time to evaluate the flag against — both flag conditions and person properties are reconstructed as they existed at that timestamp. ISO 8601 with timezone, e.g. ``2026-04-29T15:30:00Z`` or ``2026-04-29T15:30:00+00:00``. Naive timestamps (no timezone) are interpreted as UTC.
     * @nullable
     */
    timestamp?: string | null
    /** Groups for feature flag evaluation (JSON object, defaults to empty dict) */
    groups?: unknown
}

/**
 * Person properties at the time of evaluation (for historical evaluations). Properties that property access control hides from the requesting user are omitted.
 */
export type FeatureFlagTestEvaluationResponseApiPersonProperties = { [key: string]: unknown }

export interface FeatureFlagConditionPropertyAnalysisApi {
    /** Property key */
    key: string
    /** Comparison operator */
    operator: string
    /** Expected property value. Null for operators that take no value, such as `is_set` and `is_not_set`. */
    value: unknown
    /** Property type (person, group, etc.) */
    type: string
    /** Actual property value from user. Null when the property is not set, or when property access control hides it from the requesting user. */
    actual_value: unknown
    /** Whether this property condition matched */
    matched: boolean
    /** Human-readable explanation of the match result */
    explanation: string
}

export interface FeatureFlagConditionAnalysisApi {
    /** Index of this condition in the feature flag */
    index: number
    /** True when this condition was the one that determined the flag's outcome. Use this to find the winning condition — at most one condition per flag is True. */
    matched: boolean
    /** True when every property in this condition evaluated to true, regardless of whether this condition was the eventual winner. */
    properties_matched?: boolean
    /** Human-readable explanation of why this condition matched/didn't match */
    explanation: string
    /** Rollout percentage for this condition (0.0-100.0) */
    rollout_percentage: number
    /** Whether this condition matched properties but was excluded due to rollout */
    rollout_excluded: boolean
    /**
     * Variant associated with this condition. Empty or null when the condition has no variant override.
     * @nullable
     */
    variant: string | null
    /** Analysis of each property in this condition */
    properties: FeatureFlagConditionPropertyAnalysisApi[]
}

export interface FeatureFlagTestEvaluationResponseApi {
    /** Feature flag key */
    flag_key: string
    /** The evaluated value of the feature flag (boolean or variant key string) */
    result: unknown
    /** The reason for the evaluation result */
    reason: string
    /**
     * Human-readable explanation of the evaluation result. Set when the reason code is coarse, for example a non-match decided by a behavioral or real-time cohort whose membership is not fully evaluated here, which can disagree with the cohort's member list.
     * @nullable
     */
    reason_description?: string | null
    /**
     * The index of the condition that matched, if applicable. For a flag with config version 2, the zero-based index of the rule in `filters.rules` that decided the result, or null when no rule decided it.
     * @nullable
     */
    condition_index: number | null
    /** Payload associated with the flag result, if any */
    payload: unknown
    /** Person properties at the time of evaluation (for historical evaluations). Properties that property access control hides from the requesting user are omitted. */
    person_properties: FeatureFlagTestEvaluationResponseApiPersonProperties
    /**
     * The distinct_id used for rollout/variant bucketing. Echoes the caller-provided distinct_id when one was sent; null on the person_id path so the endpoint doesn't leak the person's other distinct_ids to a feature_flag:read-only token.
     * @nullable
     */
    evaluation_distinct_id: string | null
    /** Detailed analysis of each condition in the feature flag. Always empty for a flag with config version 2, which `conditions_unavailable_reason` then explains. */
    conditions: FeatureFlagConditionAnalysisApi[]
    /** Present only when `conditions` is empty because the evaluated config has no per-condition analysis. An empty list then does not mean the flag has no conditions or rules. */
    conditions_unavailable_reason?: string
}

export type FeatureFlagVersionResponseApiFilters = { [key: string]: unknown }

/**
 * Feature flag state at a given version plus reconstruction metadata.
 */
export interface FeatureFlagVersionResponseApi {
    readonly id: number
    /** @maxLength 400 */
    key: string
    name?: string
    readonly filters: FeatureFlagVersionResponseApiFilters
    active?: boolean
    deleted?: boolean
    archived?: boolean
    /**
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    version?: number | null
    /** @nullable */
    ensure_experience_continuity?: boolean | null
    /** @nullable */
    has_enriched_analytics?: boolean | null
    /** @nullable */
    is_remote_configuration?: boolean | null
    /** @nullable */
    has_encrypted_payloads?: boolean | null
    /** Specifies where this feature flag should be evaluated
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi | BlankEnumApi | null
    /** Identifier used for bucketing users into rollout and variants
     *
     * * `distinct_id` - User ID (default)
     * * `device_id` - Device ID */
    bucketing_identifier?: BucketingIdentifierEnumApi | BlankEnumApi | null
    /**
     * Last time this feature flag was called (from $feature_flag_called events)
     * @nullable
     */
    last_called_at?: string | null
    created_at?: string
    /** @nullable */
    readonly created_by: number | null
    /** False for the current version; true for reconstructed historical versions. */
    readonly is_historical: boolean
    /** @nullable */
    readonly version_timestamp: string | null
    /**
     * User from the activity log entry that produced this version.
     * @nullable
     */
    readonly modified_by: number | null
}

export interface FeatureFlagRestoreVersionRequestApi {
    /** When true, the edit lowers the flag's exposure, and the request sends no `rollback_reason`, the flag is not saved and the response is a 409 with the code `rollback_reason_required`. Send the edit again without this field to save it, with or without a `rollback_reason`. Ignored for an edit that needs approval and for a config version 2 flag. */
    ask_rollback_reason?: boolean
    /** Why this edit lowers the flag's exposure, for example a rollback after errors. Stored on the activity log entry of the edit. Not stored for an edit that needs approval or for a config version 2 flag.
     *
     * * `errors` - Errors or bugs
     * * `metrics` - Metrics got worse
     * * `planned` - It was planned
     * * `wrong_configuration` - Wrong configuration
     * * `other` - Other */
    rollback_reason?: RollbackReasonEnumApi | null
    /**
     * A free-text note for `rollback_reason`. Requires `rollback_reason`.
     * @maxLength 1000
     * @nullable
     */
    rollback_reason_note?: string | null
    /**
     * The flag's current `version`, from your most recent read of it. This is not the version to restore, which goes in the URL. The restore is refused with 409 if anyone changed the flag after this version. A flag written before versioning reads as `null`; send that back unchanged and it is read as 0.
     * @minimum 0
     * @nullable
     */
    version: number | null
}

/**
 * * `true` - true
 * * `false` - false
 * * `STALE` - STALE
 */
export type ActiveEnumApi = (typeof ActiveEnumApi)[keyof typeof ActiveEnumApi]

export const ActiveEnumApi = {
    True: 'true',
    False: 'false',
    Stale: 'STALE',
} as const

/**
 * * `boolean` - boolean
 * * `multivariant` - multivariant
 * * `experiment` - experiment
 * * `remote_config` - remote_config
 */
export type BulkDeleteFiltersTypeEnumApi =
    (typeof BulkDeleteFiltersTypeEnumApi)[keyof typeof BulkDeleteFiltersTypeEnumApi]

export const BulkDeleteFiltersTypeEnumApi = {
    Boolean: 'boolean',
    Multivariant: 'multivariant',
    Experiment: 'experiment',
    RemoteConfig: 'remote_config',
} as const

/**
 * Allowed filter keys for bulk_delete — same shape as the list endpoint's query params.
 */
export interface BulkDeleteFiltersApi {
    /** 'true' and 'false' filter on serving state, the flag's `active` column. 'STALE' returns enabled flags only, so a disabled flag is never STALE. An enabled flag matches when its last recorded `$feature_flag_called` event is more than 30 days old. With no recorded event, it matches when it is at least 30 days old and either stores `filters` as `{}` or serves one result to everyone through a release condition at 100% with no property filters. A flag with no recorded event and an empty `groups` list does not match, even when its `status` reads STALE. The reverse also happens: a multivariate flag matches when a variant is at 100% under a release condition at 100% with no property filters, or when that condition names a variant. Its `status` can still read ACTIVE, because an earlier variant in the list or an earlier targeted condition can serve a different result. In a flag of either type that mixes person and group aggregation, the filter also counts a group-aggregated condition at 100% with no property filters, which `status` does not. An SDK that sends no `$feature_flag_called` event leaves no record, so a STALE flag can still be in use.
     *
     * * `true` - true
     * * `false` - false
     * * `STALE` - STALE */
    active?: ActiveEnumApi
    /** Filter to flags created by a specific user ID. */
    created_by_id?: number
    /** Search by feature flag key or name (case-insensitive). Spaces, underscores, and hyphens count as the same separator. The words of the term must appear together and in order, so a shorter term matches more flags. */
    search?: string
    /** Filter by flag type.
     *
     * * `boolean` - boolean
     * * `multivariant` - multivariant
     * * `experiment` - experiment
     * * `remote_config` - remote_config */
    type?: BulkDeleteFiltersTypeEnumApi
    /** Filter by evaluation runtime.
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi
    /** JSON-encoded property filter to exclude. Same shape as the list endpoint. */
    excluded_properties?: string
    /** Tag names to filter by. Flags carrying at least one of these tags match. */
    tags?: string[]
    /** Tag names to exclude. Flags carrying any of these tags are filtered out. */
    excluded_tags?: string[]
    /** When true, only matches flags with at least one evaluation context. */
    has_evaluation_contexts?: boolean
    /** Filter by archived state. When omitted, archived flags are excluded. */
    archived?: boolean
}

export interface BulkDeleteRequestApi {
    /** Filter criteria — same shape as the list endpoint's query params. Mutually exclusive with `ids`. Use this to bulk-delete by search/active/tags/etc. instead of supplying explicit IDs. */
    filters?: BulkDeleteFiltersApi
    /**
     * Explicit feature flag IDs to soft-delete. Mutually exclusive with `filters`.
     * @items.minimum 1
     */
    ids?: number[]
}

/**
 * * `fully_rolled_out` - fully_rolled_out
 * * `not_rolled_out` - not_rolled_out
 * * `partial` - partial
 */
export type RolloutStateEnumApi = (typeof RolloutStateEnumApi)[keyof typeof RolloutStateEnumApi]

export const RolloutStateEnumApi = {
    FullyRolledOut: 'fully_rolled_out',
    NotRolledOut: 'not_rolled_out',
    Partial: 'partial',
} as const

export interface BulkDeleteDeletedItemApi {
    /** ID of the soft-deleted flag. */
    id: number
    /** The flag key at the time of deletion. */
    key: string
    /** Rollout state captured before deletion.
     *
     * * `fully_rolled_out` - fully_rolled_out
     * * `not_rolled_out` - not_rolled_out
     * * `partial` - partial */
    rollout_state: RolloutStateEnumApi
    /**
     * Variant key when a multivariate flag was fully rolled out to a single variant; otherwise null.
     * @nullable
     */
    active_variant: string | null
}

export interface BulkDeleteErrorItemApi {
    /** Feature flag ID — integer for valid inputs; the original raw value for invalid inputs. */
    id: unknown
    /** The flag key, when known. */
    key?: string
    /** Human-readable reason the flag could not be deleted. */
    reason: string
}

/**
 * Schema-only — referenced from ``@extend_schema(responses=...)`` to describe the wire format.
 * Never instantiate this for validation or call ``.is_valid()`` / ``.errors`` on it: the
 * declared ``errors`` field shadows DRF's inherited ``Serializer.errors`` ReturnDict property,
 * so accessing ``serializer.errors`` would return this field descriptor instead of validation
 * errors. The handler builds the response dict directly; this class exists only so drf-spectacular
 * can render the response in the OpenAPI spec and downstream generated clients.
 */
export interface BulkDeleteResponseApi {
    /** Flags successfully soft-deleted. */
    deleted: BulkDeleteDeletedItemApi[]
    /** Flags that could not be deleted, with reasons. */
    errors: BulkDeleteErrorItemApi[]
}

export interface BulkKeysRequestApi {
    /** Feature flag IDs to look up keys for. Strings of digits are also accepted; any other value is reported in the response `warning` field and otherwise ignored. */
    ids?: unknown[]
}

/**
 * Mapping of feature flag ID (as a string) to flag key, for IDs that exist in this project.
 */
export type BulkKeysResponseApiKeys = { [key: string]: string }

export interface BulkKeysResponseApi {
    /** Mapping of feature flag ID (as a string) to flag key, for IDs that exist in this project. */
    keys: BulkKeysResponseApiKeys
    /** Present when some submitted IDs were not numeric and were ignored. */
    warning?: string
}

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

export interface BulkUpdateTagsRequestApi {
    /**
     * List of object IDs to update tags on.
     * @maxItems 500
     */
    ids: number[]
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

export interface BulkUpdateTagsItemApi {
    id: number
    tags: string[]
}

export interface BulkUpdateTagsErrorApi {
    id: number
    reason: string
}

export interface BulkUpdateTagsResponseApi {
    updated: BulkUpdateTagsItemApi[]
    skipped: BulkUpdateTagsErrorApi[]
}

export type MinimalFeatureFlagApiFilters = { [key: string]: unknown }

export interface MinimalFeatureFlagApi {
    readonly id: number
    readonly team_id: number
    name?: string
    /** @maxLength 400 */
    key: string
    filters?: MinimalFeatureFlagApiFilters
    deleted?: boolean
    active?: boolean
    /** @nullable */
    ensure_experience_continuity?: boolean | null
    /**
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    version?: number | null
    /** Specifies where this feature flag should be evaluated
     *
     * * `server` - Server
     * * `client` - Client
     * * `all` - All */
    evaluation_runtime?: EvaluationRuntimeEnumApi | BlankEnumApi | null
    /** Identifier used for bucketing users into rollout and variants
     *
     * * `distinct_id` - User ID (default)
     * * `device_id` - Device ID */
    bucketing_identifier?: BucketingIdentifierEnumApi | BlankEnumApi | null
    readonly evaluation_contexts: readonly string[]
}

export interface MyFlagsResponseApi {
    feature_flag: MinimalFeatureFlagApi
    value: unknown
}

/**
 * The release condition to evaluate
 */
export type UserBlastRadiusRequestApiCondition = { [key: string]: unknown }

export interface UserBlastRadiusRequestApi {
    /** The release condition to evaluate */
    condition: UserBlastRadiusRequestApiCondition
    /**
     * Group type index for group-based flags (null for person-based flags)
     * @nullable
     */
    group_type_index?: number | null
}

export interface UserBlastRadiusResponseApi {
    /** Number of entities matching the condition (users or groups depending on group_type_index) */
    affected: number
    /** Total number of entities of this type in the project */
    total: number
}

export interface FlagValueItemApi {
    name: unknown
}

export interface FlagValueResponseApi {
    results: FlagValueItemApi[]
    refreshing: boolean
}

/**
 * * `FeatureFlag` - feature flag
 */
export type ScheduledChangeAllowedModelsEnumApi =
    (typeof ScheduledChangeAllowedModelsEnumApi)[keyof typeof ScheduledChangeAllowedModelsEnumApi]

export const ScheduledChangeAllowedModelsEnumApi = {
    FeatureFlag: 'FeatureFlag',
} as const

/**
 * * `daily` - daily
 * * `weekly` - weekly
 * * `monthly` - monthly
 * * `yearly` - yearly
 */
export type ScheduledChangeRecurrenceIntervalEnumApi =
    (typeof ScheduledChangeRecurrenceIntervalEnumApi)[keyof typeof ScheduledChangeRecurrenceIntervalEnumApi]

export const ScheduledChangeRecurrenceIntervalEnumApi = {
    Daily: 'daily',
    Weekly: 'weekly',
    Monthly: 'monthly',
    Yearly: 'yearly',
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

/**
 * Minimal read-only ChangeRequest shape for embedding on resources gated by an approval,
 * e.g. the scheduled change that carries it. Exposes just enough to show the approval state
 * and link to the change request.
 */
export interface ChangeRequestSummaryApi {
    /** ID of the approval change request. Use it to link to the change request in the UI. */
    readonly id: string
    /** Current approval state: 'pending' (awaiting approval), 'approved' (awaiting application), 'applied', 'rejected', 'expired', or 'failed'.
     *
     * * `pending` - Pending
     * * `approved` - Approved (awaiting application)
     * * `applied` - Applied
     * * `rejected` - Rejected
     * * `expired` - Expired
     * * `failed` - Failed to apply */
    readonly state: ChangeRequestStateEnumApi
}

export interface ScheduledChangeApi {
    readonly id: number
    readonly team_id: number
    /**
     * The ID of the record to modify (e.g. the feature flag ID).
     * @maxLength 200
     */
    record_id: string
    /** The type of record to modify. Currently only "FeatureFlag" is supported.
     *
     * * `FeatureFlag` - feature flag */
    model_name: ScheduledChangeAllowedModelsEnumApi
    /** The change to apply. Must include an 'operation' key and a 'value' key. Supported operations: 'update_status' (value: true/false to enable/disable the flag), 'add_release_condition' (value: object with 'groups', 'payloads', and 'multivariate' keys), 'update_variants' (value: object with 'variants' and 'payloads' keys). */
    payload: unknown
    /** ISO 8601 datetime when the change should be applied (e.g. '2025-06-01T14:00:00Z'). */
    scheduled_at: string
    /** @nullable */
    readonly executed_at: string | null
    /**
     * Return the safely formatted failure reason instead of raw data.
     * @nullable
     */
    readonly failure_reason: string | null
    readonly created_at: string
    readonly created_by: UserBasicApi
    readonly updated_at: string
    /** Whether this schedule repeats. Only the 'update_status' operation supports recurring schedules. */
    is_recurring?: boolean
    /** How often the schedule repeats. Required when is_recurring is true. One of: daily, weekly, monthly, yearly.
     *
     * * `daily` - daily
     * * `weekly` - weekly
     * * `monthly` - monthly
     * * `yearly` - yearly */
    recurrence_interval?: ScheduledChangeRecurrenceIntervalEnumApi | null
    /**
     * @maxLength 100
     * @nullable
     */
    cron_expression?: string | null
    /** @nullable */
    readonly last_executed_at: string | null
    /**
     * Optional ISO 8601 datetime after which a recurring schedule stops executing.
     * @nullable
     */
    end_date?: string | null
    /** @nullable */
    readonly timezone: string | null
    /** Summary of the approval change request gating this scheduled change. Null when no approval policy applies. The change only applies at its scheduled time if the request is approved by then. */
    readonly change_request: ChangeRequestSummaryApi | null
}

export interface PaginatedScheduledChangeListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ScheduledChangeApi[]
}

export interface PatchedScheduledChangeApi {
    readonly id?: number
    readonly team_id?: number
    /**
     * The ID of the record to modify (e.g. the feature flag ID).
     * @maxLength 200
     */
    record_id?: string
    /** The type of record to modify. Currently only "FeatureFlag" is supported.
     *
     * * `FeatureFlag` - feature flag */
    model_name?: ScheduledChangeAllowedModelsEnumApi
    /** The change to apply. Must include an 'operation' key and a 'value' key. Supported operations: 'update_status' (value: true/false to enable/disable the flag), 'add_release_condition' (value: object with 'groups', 'payloads', and 'multivariate' keys), 'update_variants' (value: object with 'variants' and 'payloads' keys). */
    payload?: unknown
    /** ISO 8601 datetime when the change should be applied (e.g. '2025-06-01T14:00:00Z'). */
    scheduled_at?: string
    /** @nullable */
    readonly executed_at?: string | null
    /**
     * Return the safely formatted failure reason instead of raw data.
     * @nullable
     */
    readonly failure_reason?: string | null
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    readonly updated_at?: string
    /** Whether this schedule repeats. Only the 'update_status' operation supports recurring schedules. */
    is_recurring?: boolean
    /** How often the schedule repeats. Required when is_recurring is true. One of: daily, weekly, monthly, yearly.
     *
     * * `daily` - daily
     * * `weekly` - weekly
     * * `monthly` - monthly
     * * `yearly` - yearly */
    recurrence_interval?: ScheduledChangeRecurrenceIntervalEnumApi | null
    /**
     * @maxLength 100
     * @nullable
     */
    cron_expression?: string | null
    /** @nullable */
    readonly last_executed_at?: string | null
    /**
     * Optional ISO 8601 datetime after which a recurring schedule stops executing.
     * @nullable
     */
    end_date?: string | null
    /** @nullable */
    readonly timezone?: string | null
    /** Summary of the approval change request gating this scheduled change. Null when no approval policy applies. The change only applies at its scheduled time if the request is approved by then. */
    readonly change_request?: ChangeRequestSummaryApi | null
}

export type FeatureFlagsStaffCacheListParams = {
    /**
     * Team ids to report cache status for (max 50 per request). Repeat the param (?team_ids=1&team_ids=2) or pass one comma-separated value (?team_ids=1,2).
     * @maxItems 50
     */
    team_ids: number[]
}

export type FeatureFlagsStaffCacheEntryRetrieveParams = {
    /**
     * Which cache to fetch: 'evaluation' (the /flags cache) or 'definitions' (the /flags/definitions local-eval cache).
     *
     * * `evaluation` - evaluation
     * * `definitions` - definitions
     * @minLength 1
     */
    cache: FeatureFlagsStaffCacheEntryRetrieveCache
    /**
     * Team id to fetch the cache entry for.
     */
    team_id: number
}

export type FeatureFlagsStaffCacheEntryRetrieveCache =
    (typeof FeatureFlagsStaffCacheEntryRetrieveCache)[keyof typeof FeatureFlagsStaffCacheEntryRetrieveCache]

export const FeatureFlagsStaffCacheEntryRetrieveCache = {
    Evaluation: 'evaluation',
    Definitions: 'definitions',
} as const

export type FeatureFlagsStaffTeamConfigListParams = {
    /**
     * Team ids to report feature-flags team config for (max 50 per request). Repeat the param (?team_ids=1&team_ids=2) or pass one comma-separated value (?team_ids=1,2).
     * @maxItems 50
     */
    team_ids: number[]
}

export type FeatureFlagsStaffTeamsListParams = {
    /**
     * Maximum number of teams to return (default 25, max 100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Search string matched against team id (exact), api_token (exact), team name (partial), organization name (partial), or organization id (exact). Non-numeric queries must be at least 2 characters so an empty or single-letter query never returns half the table; a numeric team-id lookup is allowed at a single digit.
     * @minLength 1
     */
    search: string
}

export type OrgFeatureFlagsKeysParams = {
    /**
     * Page size (max 100)
     */
    limit?: number
    /**
     * Pagination offset
     */
    offset?: number
    /**
     * Filter by key or name
     */
    search?: string
    /**
     * Teams to compare, in priority order. Defaults to all accessible teams in the org.
     */
    team_ids?: number[]
}

export type OrganizationsProjectsEvaluationContextSuggestionsDestroyParams = {
    /**
     * Name of the evaluation context to hide from (POST) or restore to (DELETE) the flag editor's suggestion list. Case-insensitive and whitespace-trimmed.
     * @minLength 1
     * @maxLength 255
     */
    context_name: string
}

export type FeatureFlagRequestUsageListParams = {
    /**
     * Inclusive start of the usage period.
     */
    date_from: string
    /**
     * Exclusive end of the usage period.
     */
    date_to: string
    /**
     * Time bucket used to group request usage. Hourly queries are limited to 8 days.
     *
     * * `hour` - hour
     * * `day` - day
     * @minLength 1
     */
    time_interval?: FeatureFlagRequestUsageListTimeInterval
}

export type FeatureFlagRequestUsageListTimeInterval =
    (typeof FeatureFlagRequestUsageListTimeInterval)[keyof typeof FeatureFlagRequestUsageListTimeInterval]

export const FeatureFlagRequestUsageListTimeInterval = {
    Hour: 'hour',
    Day: 'day',
} as const

export type FeatureFlagsListParams = {
    /**
     * 'true' and 'false' filter on serving state, the flag's `active` column. 'STALE' returns enabled flags only, so a disabled flag is never STALE. An enabled flag matches when its last recorded `$feature_flag_called` event is more than 30 days old. With no recorded event, it matches when it is at least 30 days old and either stores `filters` as `{}` or serves one result to everyone through a release condition at 100% with no property filters. A flag with no recorded event and an empty `groups` list does not match, even when its `status` reads STALE. The reverse also happens: a multivariate flag matches when a variant is at 100% under a release condition at 100% with no property filters, or when that condition names a variant. Its `status` can still read ACTIVE, because an earlier variant in the list or an earlier targeted condition can serve a different result. In a flag of either type that mixes person and group aggregation, the filter also counts a group-aggregated condition at 100% with no property filters, which `status` does not. An SDK that sends no `$feature_flag_called` event leaves no record, so a STALE flag can still be in use.
     */
    active?: FeatureFlagsListActive
    /**
     * Filter by archived state. When omitted, archived flags are excluded.
     */
    archived?: FeatureFlagsListArchived
    /**
     * Filter by the user(s) who created the feature flag. Accepts a single user ID, or a JSON-encoded / comma-separated list of user IDs to match any of them.
     */
    created_by_id?: string
    /**
     * Pass `true` to list only soft-deleted flags, which can be restored, archived or not. When omitted, deleted flags are excluded.
     */
    deleted?: FeatureFlagsListDeleted
    /**
     * When 'true', only return flags that can back an experiment: multivariate with 2-20 variants, or, for a flag with rules, an experiment rule with 2-20 variants. Any other value is ignored.
     */
    eligible_for_experiment?: FeatureFlagsListEligibleForExperiment
    /**
     * Filter feature flags by their evaluation runtime.
     */
    evaluation_runtime?: FeatureFlagsListEvaluationRuntime
    /**
     * JSON-encoded list of feature flag keys to exclude from the results.
     */
    excluded_properties?: string
    /**
     * JSON-encoded list of tag names to exclude. Flags carrying any of these tags are filtered out.
     */
    excluded_tags?: string
    /**
     * Filter feature flags by presence of evaluation contexts. 'true' returns only flags with at least one evaluation context, 'false' returns only flags without.
     */
    has_evaluation_contexts?: FeatureFlagsListHasEvaluationContexts
    /**
     * Comma-separated flag IDs, at most 200. Returns exactly those flags, including archived flags and flags that surveys or product tours own. Other filters are ignored, and soft-deleted flags are left out unless deleted=true.
     */
    ids?: string
    /**
     * Filter by exact feature flag key match. Case insensitive.
     */
    key?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Search by feature flag key or name. Case insensitive. Spaces, underscores, and hyphens count as the same separator. The words of the term must appear together and in order, so a shorter term matches more flags.
     */
    search?: string
    /**
     * JSON-encoded list of tag names to filter feature flags by.
     */
    tags?: string
    type?: FeatureFlagsListType
}

export type FeatureFlagsListActive = (typeof FeatureFlagsListActive)[keyof typeof FeatureFlagsListActive]

export const FeatureFlagsListActive = {
    Stale: 'STALE',
    False: 'false',
    True: 'true',
} as const

export type FeatureFlagsListArchived = (typeof FeatureFlagsListArchived)[keyof typeof FeatureFlagsListArchived]

export const FeatureFlagsListArchived = {
    False: 'false',
    True: 'true',
} as const

export type FeatureFlagsListDeleted = (typeof FeatureFlagsListDeleted)[keyof typeof FeatureFlagsListDeleted]

export const FeatureFlagsListDeleted = {
    False: 'false',
    True: 'true',
} as const

export type FeatureFlagsListEligibleForExperiment =
    (typeof FeatureFlagsListEligibleForExperiment)[keyof typeof FeatureFlagsListEligibleForExperiment]

export const FeatureFlagsListEligibleForExperiment = {
    True: 'true',
} as const

export type FeatureFlagsListEvaluationRuntime =
    (typeof FeatureFlagsListEvaluationRuntime)[keyof typeof FeatureFlagsListEvaluationRuntime]

export const FeatureFlagsListEvaluationRuntime = {
    All: 'all',
    Client: 'client',
    Server: 'server',
} as const

export type FeatureFlagsListHasEvaluationContexts =
    (typeof FeatureFlagsListHasEvaluationContexts)[keyof typeof FeatureFlagsListHasEvaluationContexts]

export const FeatureFlagsListHasEvaluationContexts = {
    False: 'false',
    True: 'true',
} as const

export type FeatureFlagsListType = (typeof FeatureFlagsListType)[keyof typeof FeatureFlagsListType]

export const FeatureFlagsListType = {
    Boolean: 'boolean',
    Experiment: 'experiment',
    Multivariant: 'multivariant',
    RemoteConfig: 'remote_config',
} as const

export type FeatureFlagsActivityRetrieveParams = {
    /**
     * Number of items per page
     * @minimum 1
     */
    limit?: number
    /**
     * Page number
     * @minimum 1
     */
    page?: number
}

export type FeatureFlagsCodeAnalysisTargetRetrieveParams = {
    /**
     * Repository to check, as `organization/repository`. Omit it to see which repository would be used.
     * @maxLength 255
     */
    repository?: string
}

export type FeatureFlagsReplicationPreviewRetrieveParams = {
    /**
     * ID of the project to preview the replication to.
     */
    target_project_id: number
}

export type FeatureFlagsAllActivityRetrieveParams = {
    /**
     * Number of items per page
     * @minimum 1
     */
    limit?: number
    /**
     * Page number
     * @minimum 1
     */
    page?: number
}

export type FeatureFlagsEvaluationReasonsRetrieveParams = {
    /**
     * User distinct ID
     * @minLength 1
     */
    distinct_id: string
    /**
     * Optional list of flag keys to scope the response to. When omitted, evaluation reasons are returned for every flag in the project, which can be a very large payload on projects with many flags. Pass the specific flag(s) you are debugging to keep the response small. Accepts either repeated query params (flag_keys=a&flag_keys=b) or a JSON array string (flag_keys=["a","b"]).
     */
    flag_keys?: string[]
    /**
     * Groups for feature flag evaluation (JSON object string)
     */
    groups?: string
}

export type FeatureFlagsMyFlagsRetrieveParams = {
    /**
     * Optional list of flag keys to scope the response to. When omitted, every flag in the project is returned with its evaluated value, which can be a very large payload on projects with many flags. Pass the specific flag(s) you want to check to keep the response small. Accepts either repeated query params (flag_keys=a&flag_keys=b) or a JSON array string (flag_keys=["a","b"]).
     */
    flag_keys?: string[]
    /**
     * Groups for feature flag evaluation (JSON object string)
     */
    groups?: string
}

export type FlagValueValuesRetrieveParams = {
    /**
     * The flag ID
     */
    key?: string
}

export type ScheduledChangesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * Filter by model type. Use "FeatureFlag" to see feature flag schedules.
     */
    model_name?: string
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter by the ID of a specific feature flag.
     */
    record_id?: string
    /**
     * Comma-separated feature flag IDs. Returns the schedules of any of them, at most 200 IDs.
     */
    record_ids?: string
}
