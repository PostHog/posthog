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
 * * `ready` - Ready
 * * `generating` - Generating
 * * `ai_not_approved` - Ai Not Approved
 * * `unavailable` - Unavailable
 */
export type DataSuggestionsStatusEnumApi =
    (typeof DataSuggestionsStatusEnumApi)[keyof typeof DataSuggestionsStatusEnumApi]

export const DataSuggestionsStatusEnumApi = {
    Ready: 'ready',
    Generating: 'generating',
    AiNotApproved: 'ai_not_approved',
    Unavailable: 'unavailable',
} as const

/**
 * * `not_yet` - Not Yet
 * * `regulars` - Regulars
 * * `lapsed` - Lapsed
 */
export type AudienceSuggestionKindEnumApi =
    (typeof AudienceSuggestionKindEnumApi)[keyof typeof AudienceSuggestionKindEnumApi]

export const AudienceSuggestionKindEnumApi = {
    NotYet: 'not_yet',
    Regulars: 'regulars',
    Lapsed: 'lapsed',
} as const

export interface AudienceSuggestionApi {
    /** Opaque id of this suggestion, valid while the suggestions stay cached. */
    id: string
    /** Suggested audience name, written by AI from the project's events. */
    name: string
    /** Who the people are and what to tell them. Used as the cohort description and the email brief. */
    description: string
    /** One sentence on why the audience is worth a broadcast. */
    reason: string
    /** not_yet: did event in the window but not missing_event. regulars: did event at least min_count times in the window. lapsed: did event in the last 90 days but not in the window.
     *
     * * `not_yet` - Not Yet
     * * `regulars` - Regulars
     * * `lapsed` - Lapsed */
    kind: AudienceSuggestionKindEnumApi
    /** The project event the audience is built on. */
    event: string
    /**
     * For not_yet: the event the audience has not done yet. Null otherwise.
     * @nullable
     */
    missing_event: string | null
    /** The time window in days. */
    window_days: number
    /**
     * For regulars: how many times the event must happen in the window.
     * @nullable
     */
    min_count: number | null
    /**
     * Roughly how many people in the audience have an email address, counted when the suggestion was made. Null while the count runs, or when it failed.
     * @nullable
     */
    reachable_count: number | null
    /** The audience's cohort filters, in the cohorts endpoint's `filters` format. Saved as a static cohort. */
    cohort_filters: unknown
}

export interface AudienceSuggestionsResponseApi {
    /** ready when suggestions were made (the list can still be empty), generating while a background run makes them (poll current until it ends, the list can already hold cards being counted), ai_not_approved when the organization has not approved AI data processing, unavailable when nothing was made or the run failed.
     *
     * * `ready` - Ready
     * * `generating` - Generating
     * * `ai_not_approved` - Ai Not Approved
     * * `unavailable` - Unavailable */
    status: DataSuggestionsStatusEnumApi
    /** Up to 3 suggested broadcast audiences. */
    suggestions: AudienceSuggestionApi[]
}

export interface DataSuggestionGenerateRequestApi {
    /** Make new suggestions even when the cached ones are still valid. */
    refresh?: boolean
}

/**
 * * `team` - Only team
 * * `organization` - Organization
 * * `global` - Global
 */
export type HogFlowTemplateScopeEnumApi = (typeof HogFlowTemplateScopeEnumApi)[keyof typeof HogFlowTemplateScopeEnumApi]

export const HogFlowTemplateScopeEnumApi = {
    Team: 'team',
    Organization: 'organization',
    Global: 'global',
} as const

export interface HogFlowMaskingApi {
    /**
     * Seconds (60 to ~94M / 3y) to suppress repeat firings of the same hash.
     * @minimum 60
     * @maximum 94608000
     * @nullable
     */
    ttl?: number | null
    /**
     * Fire once per N matches of the same hash within ttl — a sampler: N=3 fires on the 1st, 4th, 7th… match. Omit to fire on the first match, then suppress repeats within ttl.
     * @nullable
     */
    threshold?: number | null
    /** HogQL template defining the dedup/grouping key, e.g. '{person.id}' (once per person) within ttl. */
    hash: string
    /** Auto-compiled from hash. Do not set. */
    bytecode?: unknown
}

/**
 * * `exit_on_conversion` - Conversion
 * * `exit_on_trigger_not_matched` - Trigger Not Matched
 * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
 * * `exit_only_at_end` - Only At End
 */
export type ExitConditionEnumApi = (typeof ExitConditionEnumApi)[keyof typeof ExitConditionEnumApi]

export const ExitConditionEnumApi = {
    ExitOnConversion: 'exit_on_conversion',
    ExitOnTriggerNotMatched: 'exit_on_trigger_not_matched',
    ExitOnTriggerNotMatchedOrConversion: 'exit_on_trigger_not_matched_or_conversion',
    ExitOnlyAtEnd: 'exit_only_at_end',
} as const

/**
 * * `continue` - continue
 * * `abort` - abort
 */
export type OnErrorEnumApi = (typeof OnErrorEnumApi)[keyof typeof OnErrorEnumApi]

export const OnErrorEnumApi = {
    Continue: 'continue',
    Abort: 'abort',
} as const

/**
 * * `events` - events
 * * `internal-events` - internal-events
 * * `person-updates` - person-updates
 * * `data-warehouse-table` - data-warehouse-table
 * * `data-warehouse-view` - data-warehouse-view
 */
export type HogFunctionFiltersSourceEnumApi =
    (typeof HogFunctionFiltersSourceEnumApi)[keyof typeof HogFunctionFiltersSourceEnumApi]

export const HogFunctionFiltersSourceEnumApi = {
    Events: 'events',
    InternalEvents: 'internal-events',
    PersonUpdates: 'person-updates',
    DataWarehouseTable: 'data-warehouse-table',
    DataWarehouseView: 'data-warehouse-view',
} as const

export type HogFlowFiltersApiActionsItem = { [key: string]: unknown }

export type HogFlowFiltersApiEventsItem = { [key: string]: unknown }

export type HogFlowFiltersApiDataWarehouseItem = { [key: string]: unknown }

export type HogFlowFiltersApiPropertiesItem = { [key: string]: unknown }

export interface HogFlowFiltersApi {
    source?: HogFunctionFiltersSourceEnumApi
    actions?: HogFlowFiltersApiActionsItem[]
    events?: HogFlowFiltersApiEventsItem[]
    data_warehouse?: HogFlowFiltersApiDataWarehouseItem[]
    properties?: HogFlowFiltersApiPropertiesItem[]
    bytecode?: unknown
    transpiled?: unknown
    filter_test_accounts?: boolean
    bytecode_error?: string
    bytecode_contract?: string
}

/**
 * * `trigger` - trigger
 * * `function` - function
 * * `function_email` - function_email
 * * `function_sms` - function_sms
 * * `function_push` - function_push
 * * `delay` - delay
 * * `wait_until_condition` - wait_until_condition
 * * `wait_until_time_window` - wait_until_time_window
 * * `conditional_branch` - conditional_branch
 * * `random_cohort_branch` - random_cohort_branch
 * * `exit` - exit
 * * `email_sandbox` - email_sandbox
 * * `ab_test` - ab_test
 */
export type HogFlowActionTypeEnumApi = (typeof HogFlowActionTypeEnumApi)[keyof typeof HogFlowActionTypeEnumApi]

export const HogFlowActionTypeEnumApi = {
    Trigger: 'trigger',
    Function: 'function',
    FunctionEmail: 'function_email',
    FunctionSms: 'function_sms',
    FunctionPush: 'function_push',
    Delay: 'delay',
    WaitUntilCondition: 'wait_until_condition',
    WaitUntilTimeWindow: 'wait_until_time_window',
    ConditionalBranch: 'conditional_branch',
    RandomCohortBranch: 'random_cohort_branch',
    Exit: 'exit',
    EmailSandbox: 'email_sandbox',
    AbTest: 'ab_test',
} as const

/**
 * Custom action serializer for templates that skips input validation
 * (since templates should have default/empty values).
 */
export interface HogFlowTemplateActionApi {
    id: string
    /** @maxLength 400 */
    name: string
    description?: string
    /** On failure: continue (skip the action and proceed) or abort (stop the run).
     *
     * * `continue` - continue
     * * `abort` - abort */
    on_error?: OnErrorEnumApi | null
    created_at?: number
    updated_at?: number
    filters?: HogFlowFiltersApi | null
    /** One of: trigger | function | function_email | function_sms | function_push | delay | wait_until_condition | wait_until_time_window | conditional_branch | random_cohort_branch | exit | email_sandbox | ab_test.
     *
     * * `trigger` - trigger
     * * `function` - function
     * * `function_email` - function_email
     * * `function_sms` - function_sms
     * * `function_push` - function_push
     * * `delay` - delay
     * * `wait_until_condition` - wait_until_condition
     * * `wait_until_time_window` - wait_until_time_window
     * * `conditional_branch` - conditional_branch
     * * `random_cohort_branch` - random_cohort_branch
     * * `exit` - exit
     * * `email_sandbox` - email_sandbox
     * * `ab_test` - ab_test */
    type: HogFlowActionTypeEnumApi
    config: unknown
    output_variable?: unknown
}

/**
 * @nullable
 */
export type HogFlowTemplateApiCreatedBy = { [key: string]: unknown } | null

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type HogFlowTemplateApiVariablesItem = { [key: string]: string }

/**
 * Serializer for creating hog flow templates.
 * Validates and sanitizes the workflow before creating it as a template.
 */
export interface HogFlowTemplateApi {
    /** ID of the template. */
    readonly id: string
    /**
     * Template name.
     * @maxLength 400
     */
    name: string
    /** Template description. */
    description?: string
    /**
     * URL of the image shown on the template card.
     * @maxLength 8201
     * @nullable
     */
    image_url?: string | null
    /** Tags for filtering templates. */
    tags?: string[]
    /** Who can use the template: this project only, or every project in the organization.
     *
     * * `team` - Only team
     * * `organization` - Organization
     * * `global` - Global */
    scope: HogFlowTemplateScopeEnumApi
    /** When the template was created. */
    readonly created_at: string
    /** @nullable */
    readonly created_by: HogFlowTemplateApiCreatedBy
    /** When the template was last updated. */
    readonly updated_at: string
    /** Trigger config. Set from the config of the trigger action on save. */
    trigger?: unknown
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal config. */
    conversion?: unknown
    /** When a person exits a workflow created from the template.
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Connections between the actions. */
    edges?: unknown
    actions: HogFlowTemplateActionApi[]
    /**
     * ID of the abort action.
     * @maxLength 400
     * @nullable
     */
    abort_action?: string | null
    variables?: HogFlowTemplateApiVariablesItem[]
}

export interface PaginatedHogFlowTemplateListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: HogFlowTemplateApi[]
}

/**
 * @nullable
 */
export type PatchedHogFlowTemplateApiCreatedBy = { [key: string]: unknown } | null

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type PatchedHogFlowTemplateApiVariablesItem = { [key: string]: string }

/**
 * Serializer for creating hog flow templates.
 * Validates and sanitizes the workflow before creating it as a template.
 */
export interface PatchedHogFlowTemplateApi {
    /** ID of the template. */
    readonly id?: string
    /**
     * Template name.
     * @maxLength 400
     */
    name?: string
    /** Template description. */
    description?: string
    /**
     * URL of the image shown on the template card.
     * @maxLength 8201
     * @nullable
     */
    image_url?: string | null
    /** Tags for filtering templates. */
    tags?: string[]
    /** Who can use the template: this project only, or every project in the organization.
     *
     * * `team` - Only team
     * * `organization` - Organization
     * * `global` - Global */
    scope?: HogFlowTemplateScopeEnumApi
    /** When the template was created. */
    readonly created_at?: string
    /** @nullable */
    readonly created_by?: PatchedHogFlowTemplateApiCreatedBy
    /** When the template was last updated. */
    readonly updated_at?: string
    /** Trigger config. Set from the config of the trigger action on save. */
    trigger?: unknown
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal config. */
    conversion?: unknown
    /** When a person exits a workflow created from the template.
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Connections between the actions. */
    edges?: unknown
    actions?: HogFlowTemplateActionApi[]
    /**
     * ID of the abort action.
     * @maxLength 400
     * @nullable
     */
    abort_action?: string | null
    variables?: PatchedHogFlowTemplateApiVariablesItem[]
}

/**
 * * `draft` - Draft
 * * `active` - Active
 * * `archived` - Archived
 */
export type HogFlowStateEnumApi = (typeof HogFlowStateEnumApi)[keyof typeof HogFlowStateEnumApi]

export const HogFlowStateEnumApi = {
    Draft: 'draft',
    Active: 'active',
    Archived: 'archived',
} as const

/**
 * * `loops` - Loops
 * * `broadcasts` - Broadcasts
 * * `transactional_emails` - Transactional emails
 * * `transactional_email_keys` - Transactional email keys
 * * `transactional_push` - Transactional push notifications
 */
export type HogFlowOriginProductEnumApi = (typeof HogFlowOriginProductEnumApi)[keyof typeof HogFlowOriginProductEnumApi]

export const HogFlowOriginProductEnumApi = {
    Loops: 'loops',
    Broadcasts: 'broadcasts',
    TransactionalEmails: 'transactional_emails',
    TransactionalEmailKeys: 'transactional_email_keys',
    TransactionalPush: 'transactional_push',
} as const

export type WorkflowKindEnumApi = (typeof WorkflowKindEnumApi)[keyof typeof WorkflowKindEnumApi]

export const WorkflowKindEnumApi = {
    Messaging: 'messaging',
    Automation: 'automation',
    Loop: 'loop',
    Broadcast: 'broadcast',
    TransactionalEmail: 'transactional_email',
    TransactionalPush: 'transactional_push',
} as const

/**
 * * `email` - Email
 * * `sms` - SMS
 * * `push` - Push
 */
export type MessageChannelEnumApi = (typeof MessageChannelEnumApi)[keyof typeof MessageChannelEnumApi]

export const MessageChannelEnumApi = {
    Email: 'email',
    Sms: 'sms',
    Push: 'push',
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

export interface HogFlowLastRunApi {
    /** The task this run belongs to. */
    readonly task_id: string
    /** Status of the task's newest run: not_started, queued, in_progress, completed, failed or cancelled. */
    readonly status: string
    /** When the run started, or when the task was created if it has no run yet. */
    readonly ran_at: string
}

/**
 * * `test_sender_live` - Test sender live
 */
export type HogFlowWarningCodeEnumApi = (typeof HogFlowWarningCodeEnumApi)[keyof typeof HogFlowWarningCodeEnumApi]

export const HogFlowWarningCodeEnumApi = {
    TestSenderLive: 'test_sender_live',
} as const

export interface HogFlowWarningApi {
    /** test_sender_live: the workflow is enabled and at least one email step sends from the PostHog test sender. Those steps reach only verified members of the organization.
     *
     * * `test_sender_live` - Test sender live */
    readonly code: HogFlowWarningCodeEnumApi
    /** What to tell the user, with the link that fixes it. */
    readonly message: string
}

/**
 * Mixin for serializers to add user access control fields
 */
export interface HogFlowMinimalApi {
    readonly id: string
    /** @nullable */
    readonly name: string | null
    readonly description: string
    /** Tags for organizing workflows, for example by team or use case. Sorted by name. */
    readonly tags: readonly string[]
    readonly version: number
    readonly status: HogFlowStateEnumApi
    readonly origin_product: HogFlowOriginProductEnumApi | null
    /** What the workflow is: the surface that owns it (loop, broadcast, transactional email or push), else messaging when a live step sends email, SMS or push, else automation. */
    readonly kind: WorkflowKindEnumApi
    /** Channels the live steps send on: email, sms or push. Empty when no step sends a message. */
    readonly channels: readonly MessageChannelEnumApi[]
    readonly created_at: string
    readonly created_by: UserBasicApi
    readonly updated_at: string
    readonly trigger: unknown
    readonly trigger_masking: unknown
    readonly conversion: unknown
    readonly exit_condition: ExitConditionEnumApi
    readonly email_sending_rate_limit: unknown
    readonly edges: unknown
    readonly actions: unknown
    /** Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it with the publish endpoint or throw it away with discard_draft. */
    readonly draft: unknown
    /** @nullable */
    readonly abort_action: string | null
    readonly variables: unknown
    readonly billable_action_types: unknown
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
    /** Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run. */
    readonly last_run: HogFlowLastRunApi | null
    /**
     * How many suggested changes are waiting for a person on this workflow. Counted on the list only.
     * @nullable
     */
    readonly pending_suggestions: number | null
    /**
     * Whether someone turned suggestions on for this workflow. Read on the list only.
     * @nullable
     */
    readonly suggestions_enabled: boolean | null
    /** Problems with how the live workflow sends that the user must hear about. Empty when there are none. Relay each message to the user. */
    readonly warnings: readonly HogFlowWarningApi[]
}

export interface PaginatedHogFlowMinimalListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: HogFlowMinimalApi[]
}

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type HogFlowApiVariablesItem = { [key: string]: string }

/**
 * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
 * @nullable
 */
export type HogFlowApiActionRedirects = { [key: string]: string } | null

export interface HogFlowConversionEventApi {
    /** Event/action filters for this conversion event, same shape as trigger filters: {events: [{id, name, type: 'events', properties?: [<cond>]}], actions?: [...], properties?: [<cond>]}. bytecode is compiled server-side. */
    filters: HogFlowFiltersApi
}

export type HogFlowConversionApiFiltersItem = { [key: string]: unknown }

export interface HogFlowConversionApi {
    /** Property-based conversion conditions, as an ARRAY of property filters: [{key, value, operator, type: event|person|group}, ...]. Event-based goals do NOT go here — put them in 'events'. Empty array = any event within the window converts. */
    filters?: HogFlowConversionApiFiltersItem[]
    /** Event-based conversion goals: [{filters: {events: [{id, name, type: 'events'}], ...}}]. */
    events?: HogFlowConversionEventApi[]
    /**
     * How long after entering the workflow a conversion still counts, as a duration string: '7d', '12h', '30m', '45s'. Same form the delay steps use. Must be longer than zero, and at most '365d'. Omit it to use the default of 90 days.
     * @maxLength 32
     * @nullable
     * @pattern ^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)[dhms]$
     */
    window?: string | null
    /** Compiled server-side from 'filters'. Do not set; ignored if sent. */
    bytecode?: unknown
}

/**
 * * `minute` - minute
 * * `hour` - hour
 */
export type HogFlowEmailSendingRateLimitPeriodEnumApi =
    (typeof HogFlowEmailSendingRateLimitPeriodEnumApi)[keyof typeof HogFlowEmailSendingRateLimitPeriodEnumApi]

export const HogFlowEmailSendingRateLimitPeriodEnumApi = {
    Minute: 'minute',
    Hour: 'hour',
} as const

export interface HogFlowEmailSendingRateLimitApi {
    /**
     * Maximum number of emails this workflow sends per period.
     * @minimum 1
     * @maximum 1000000
     */
    count: number
    /** Window the count applies to. Sends over the limit are delayed until capacity frees up, not dropped.
     *
     * * `minute` - minute
     * * `hour` - hour */
    period: HogFlowEmailSendingRateLimitPeriodEnumApi
}

/**
 * * `continue` - continue
 * * `branch` - branch
 */
export type HogFlowEdgeTypeEnumApi = (typeof HogFlowEdgeTypeEnumApi)[keyof typeof HogFlowEdgeTypeEnumApi]

export const HogFlowEdgeTypeEnumApi = {
    Continue: 'continue',
    Branch: 'branch',
} as const

export interface HogFlowEdgeApi {
    /** Target action id. */
    to: string
    /** continue: fall-through (sequential or the no-match path of conditional_branch). branch: requires 'index' matching config.conditions[index].
     *
     * * `continue` - continue
     * * `branch` - branch */
    type: HogFlowEdgeTypeEnumApi
    /** Required for type='branch'. conditional_branch: index into config.conditions[index]. random_cohort_branch: index into config.cohorts[index]. ab_test: index into config.arms[index], so index 0 is control. wait_until_condition: use index:0 — it advances via the index:0 branch edge when it resolves (a condition match or an events entry firing). */
    index?: number
    /** Source action id. */
    from: string
}

/**
 * Type-specific config keyed by action type. trigger: {type: event|webhook|manual|batch|schedule|tracking_pixel|internal-event, filters?}. An active event trigger must name at least one event, action or property filter; with filters.source 'person-updates' that means at least one property filter. internal-event requires filters.events naming one or more allowed event ids, and runs once for each matching event on the internal-events stream. Runs are person-less, so person-dependent steps are rejected. $slack_message_received takes filters: {properties: [<cond>]} over the message properties (channel, user, bot_id, text, subtype, is_thread_reply), and requires an exact-match channel filter; without one it runs on every message in every connected channel. $github_event_received takes filters: {properties: [<cond>]} over the delivery properties (repository, event_type, action, sender, bot_sender, own_app, author_association, actor_access, title, body, review_state, branch, repository_visibility), and requires exact-match repository and event_type filters; without them it runs on every delivery from every connected repository. webhook and manual triggers also require template_id: 'template-source-webhook', and tracking_pixel requires template_id: 'template-source-webhook-pixel'. filters shape: {events: [{id, name, type:'events', properties:[<cond>]}], properties:[<cond>], actions:[...], filter_test_accounts:<bool>}. <cond>: {key, value, operator, type: event|person|group}, or {key: 'id', type: 'cohort', value: <cohort_id>, operator: 'in'} to reference a cohort. batch triggers may set filters.audience_type: 'persons' (default) or 'accounts'. An accounts audience fans out one run per customer analytics account and takes account filters instead: properties entries of type 'account_custom_property' (key = definition id), plus tag_names: [<str>], assignment_status: 'all'|'assigned'|'unassigned', and assigned_to_user_ids: [<int>] when assignment_status is 'assigned'. all_roles_unassigned remains accepted for workflows saved before assignment_status was added. function*: {template_id, inputs: {<key>: {value: <str>}}}. Wrap values in {value:...} to enable hog templating ({person.x}, {event.x}); flat strings won't interpolate. function_email also accepts tracking_enabled?: <bool> (default true) - when false, no open pixel is injected, links are not rewritten, and the send skips ESP-level open/click tracking, so opens and clicks are not recorded for that step (delivery/bounce/unsubscribe still are). function_email also accepts run_link_tag_enabled?: <bool> (default true) - when false, tracked link clicks in that email are not connected to the sessions they start. The project setting workflows_config.email_workflow_run_link_tag_enabled turns it off for every email. function_email also accepts click_tracking_enabled?: <bool> (defaults to false when sensitive is true, true otherwise) to override link click tracking without turning off opens. function_push also accepts sensitive?: <bool> (default false) - when true, the notification is still sent but PostHog keeps no copy of its title, subtitle, body or image, and the run keeps no variables, so it can't be rerun. email_sandbox: {message_category_id?, message_category_type?: marketing|transactional, inputs: {email: {templating: hog|liquid, value: {to: {email, name?}, subject, preheader?, text?, html?, design?}}}}. Sends from the PostHog test sender to members of the organization only, so it takes no sender, reply-to, template, headers or attachments. Needs text or html. Only workflows, not broadcasts or templates, can hold it. Dictionary input values are template strings too — write booleans/numbers as single-expression templates ('{true}', '{42}'), which evaluate to the typed value. delay: waits a fixed span or until a per-person/-event date — set EXACTLY ONE of delay_duration or delay_until. {delay_duration: '<number><unit>'} where unit is s|m|h|d, at most 365d, 24h, 60m or 60s. Fractions OK ('1.5d'=36h). A larger value is rejected. delay_until: {expression: '<SQL>', offset?: '<±number><unit>'} waits until the date expression evaluates to (an ISO string, unix seconds, or a date value all resolve to the same instant); offset is a signed duration shifting it ('-1d' a day before, '2h' two hours after). expression is compiled server-side, so any bytecode sent with it is discarded. A person property is person.properties.<key>; an event property is properties.<key>, as the 'event.' prefix resolves to nothing and aborts the run. Optional timezone (IANA name), use_person_timezone (read $geoip_time_zone) and fallback_timezone decide which zone a date with no offset of its own is read in; a date that states an offset, and unix seconds, ignore them. Default UTC. Optional sibling max_delay_duration (default 30d, at most 365d, same '<number><unit>' format) caps how far past the step's start the wait may run. conditional_branch: {conditions: [{filters}, ...]}. Index N matches the 'branch' edge with index:N. random_cohort_branch: {cohorts: [{percentage: <number>, name?}, ...]}. Index N matches the 'branch' edge with index:N; percentages are relative weights, so they should sum to 100 but a total above or below that still splits traffic in the given proportions. wait_until_condition: {condition: {filters}, events?: [{filters: {events: [{id, name, type: 'events'}], actions?: [...]}, name?}], max_wait_duration: <duration>} (same format as delay, at most 30d). Continues when condition.filters match OR any events entry fires; each events entry must target at least one event or action. On resolution (a condition match or any events entry firing) it advances via the 'branch' edge with index:0; the max_wait_duration timeout falls through the 'continue' edge. ab_test: {arms: [{key: 'control', weight}, {key, weight, holdout?}], metric: 'conversion' | 'clicks', goal?}. Splits people between control and one challenger, and each person keeps their arm. goal: the test's own conversion goal, same shape as the workflow's conversion (events, filters, window); required when metric is 'conversion'. Its window defaults to '7d'. Once the workflow is published, config is {experiment_id} and that experiment holds the split, metric and goal. Weights are whole percents that add up to 100. holdout: true makes the challenger an empty arm that sends nothing. Wire one 'branch' edge per arm: index 0 is control, index 1 the challenger. Needs an event, cohort or persons batch trigger. Saving doesn't check the arm wiring, the trigger or what the goal matches, and publishing a workflow with an A/B test step is refused for now. exit: {reason}.
 */
export type HogFlowActionApiConfig =
    | { [key: string]: unknown }
    | {
          /** Property-based wait condition; continues when the person matches. A condition with no property filters is ignored — the wait then relies on 'events' and the max_wait_duration timeout. */
          condition?: {
              /** Property conditions, e.g. {properties: [{key, value, operator, type}]}. */
              filters?: HogFlowFiltersApi | null
              /** Optional display name. */
              name?: string
          }
          /** Events to wait for: continues when ANY entry fires (OR'd with 'condition'). Each entry: {filters: {events: [{id, name, type: 'events'}], actions?: [...]}, name?}. */
          events?: {
              /** Event/action filters; the workflow wakes when a matching event fires. Must target at least one event or action (entries targeting neither are dropped). */
              filters?: HogFlowFiltersApi | null
              /** Optional display name. */
              name?: string
          }[]
          /** '<number><unit>' with unit s|m|h|d, e.g. '30m' (same rules as delay). */
          max_wait_duration: string
      }

export interface HogFlowActionApi {
    /**
     * Unique node ID within the workflow.
     * @maxLength 200
     */
    id: string
    /**
     * Display name.
     * @maxLength 400
     */
    name: string
    /** Optional description. */
    description?: string
    /** On failure: continue (skip the action and proceed) or abort (stop the run).
     *
     * * `continue` - continue
     * * `abort` - abort */
    on_error?: OnErrorEnumApi | null
    /** Created at (epoch ms). Frontend-managed. */
    created_at?: number
    /** Updated at (epoch ms). Frontend-managed. */
    updated_at?: number
    /** Property filters gating this action. */
    filters?: HogFlowFiltersApi | null
    /** One of: trigger | function | function_email | function_sms | function_push | delay | wait_until_condition | wait_until_time_window | conditional_branch | random_cohort_branch | exit | email_sandbox | ab_test.
     *
     * * `trigger` - trigger
     * * `function` - function
     * * `function_email` - function_email
     * * `function_sms` - function_sms
     * * `function_push` - function_push
     * * `delay` - delay
     * * `wait_until_condition` - wait_until_condition
     * * `wait_until_time_window` - wait_until_time_window
     * * `conditional_branch` - conditional_branch
     * * `random_cohort_branch` - random_cohort_branch
     * * `exit` - exit
     * * `email_sandbox` - email_sandbox
     * * `ab_test` - ab_test */
    type: HogFlowActionTypeEnumApi
    /** Type-specific config keyed by action type. trigger: {type: event|webhook|manual|batch|schedule|tracking_pixel|internal-event, filters?}. An active event trigger must name at least one event, action or property filter; with filters.source 'person-updates' that means at least one property filter. internal-event requires filters.events naming one or more allowed event ids, and runs once for each matching event on the internal-events stream. Runs are person-less, so person-dependent steps are rejected. $slack_message_received takes filters: {properties: [<cond>]} over the message properties (channel, user, bot_id, text, subtype, is_thread_reply), and requires an exact-match channel filter; without one it runs on every message in every connected channel. $github_event_received takes filters: {properties: [<cond>]} over the delivery properties (repository, event_type, action, sender, bot_sender, own_app, author_association, actor_access, title, body, review_state, branch, repository_visibility), and requires exact-match repository and event_type filters; without them it runs on every delivery from every connected repository. webhook and manual triggers also require template_id: 'template-source-webhook', and tracking_pixel requires template_id: 'template-source-webhook-pixel'. filters shape: {events: [{id, name, type:'events', properties:[<cond>]}], properties:[<cond>], actions:[...], filter_test_accounts:<bool>}. <cond>: {key, value, operator, type: event|person|group}, or {key: 'id', type: 'cohort', value: <cohort_id>, operator: 'in'} to reference a cohort. batch triggers may set filters.audience_type: 'persons' (default) or 'accounts'. An accounts audience fans out one run per customer analytics account and takes account filters instead: properties entries of type 'account_custom_property' (key = definition id), plus tag_names: [<str>], assignment_status: 'all'|'assigned'|'unassigned', and assigned_to_user_ids: [<int>] when assignment_status is 'assigned'. all_roles_unassigned remains accepted for workflows saved before assignment_status was added. function*: {template_id, inputs: {<key>: {value: <str>}}}. Wrap values in {value:...} to enable hog templating ({person.x}, {event.x}); flat strings won't interpolate. function_email also accepts tracking_enabled?: <bool> (default true) - when false, no open pixel is injected, links are not rewritten, and the send skips ESP-level open/click tracking, so opens and clicks are not recorded for that step (delivery/bounce/unsubscribe still are). function_email also accepts run_link_tag_enabled?: <bool> (default true) - when false, tracked link clicks in that email are not connected to the sessions they start. The project setting workflows_config.email_workflow_run_link_tag_enabled turns it off for every email. function_email also accepts click_tracking_enabled?: <bool> (defaults to false when sensitive is true, true otherwise) to override link click tracking without turning off opens. function_push also accepts sensitive?: <bool> (default false) - when true, the notification is still sent but PostHog keeps no copy of its title, subtitle, body or image, and the run keeps no variables, so it can't be rerun. email_sandbox: {message_category_id?, message_category_type?: marketing|transactional, inputs: {email: {templating: hog|liquid, value: {to: {email, name?}, subject, preheader?, text?, html?, design?}}}}. Sends from the PostHog test sender to members of the organization only, so it takes no sender, reply-to, template, headers or attachments. Needs text or html. Only workflows, not broadcasts or templates, can hold it. Dictionary input values are template strings too — write booleans/numbers as single-expression templates ('{true}', '{42}'), which evaluate to the typed value. delay: waits a fixed span or until a per-person/-event date — set EXACTLY ONE of delay_duration or delay_until. {delay_duration: '<number><unit>'} where unit is s|m|h|d, at most 365d, 24h, 60m or 60s. Fractions OK ('1.5d'=36h). A larger value is rejected. delay_until: {expression: '<SQL>', offset?: '<±number><unit>'} waits until the date expression evaluates to (an ISO string, unix seconds, or a date value all resolve to the same instant); offset is a signed duration shifting it ('-1d' a day before, '2h' two hours after). expression is compiled server-side, so any bytecode sent with it is discarded. A person property is person.properties.<key>; an event property is properties.<key>, as the 'event.' prefix resolves to nothing and aborts the run. Optional timezone (IANA name), use_person_timezone (read $geoip_time_zone) and fallback_timezone decide which zone a date with no offset of its own is read in; a date that states an offset, and unix seconds, ignore them. Default UTC. Optional sibling max_delay_duration (default 30d, at most 365d, same '<number><unit>' format) caps how far past the step's start the wait may run. conditional_branch: {conditions: [{filters}, ...]}. Index N matches the 'branch' edge with index:N. random_cohort_branch: {cohorts: [{percentage: <number>, name?}, ...]}. Index N matches the 'branch' edge with index:N; percentages are relative weights, so they should sum to 100 but a total above or below that still splits traffic in the given proportions. wait_until_condition: {condition: {filters}, events?: [{filters: {events: [{id, name, type: 'events'}], actions?: [...]}, name?}], max_wait_duration: <duration>} (same format as delay, at most 30d). Continues when condition.filters match OR any events entry fires; each events entry must target at least one event or action. On resolution (a condition match or any events entry firing) it advances via the 'branch' edge with index:0; the max_wait_duration timeout falls through the 'continue' edge. ab_test: {arms: [{key: 'control', weight}, {key, weight, holdout?}], metric: 'conversion' | 'clicks', goal?}. Splits people between control and one challenger, and each person keeps their arm. goal: the test's own conversion goal, same shape as the workflow's conversion (events, filters, window); required when metric is 'conversion'. Its window defaults to '7d'. Once the workflow is published, config is {experiment_id} and that experiment holds the split, metric and goal. Weights are whole percents that add up to 100. holdout: true makes the challenger an empty arm that sends nothing. Wire one 'branch' edge per arm: index 0 is control, index 1 the challenger. Needs an event, cohort or persons batch trigger. Saving doesn't check the arm wiring, the trigger or what the goal matches, and publishing a workflow with an A/B test step is refused for now. exit: {reason}. */
    config: HogFlowActionApiConfig
    /** Output variable for downstream actions: {key, result_path?, spread?, label?} or a list of those. */
    output_variable?: unknown
}

/**
 * * `active` - Active
 * * `paused` - Paused
 * * `completed` - Completed
 */
export type HogFlowScheduleStatusEnumApi =
    (typeof HogFlowScheduleStatusEnumApi)[keyof typeof HogFlowScheduleStatusEnumApi]

export const HogFlowScheduleStatusEnumApi = {
    Active: 'active',
    Paused: 'paused',
    Completed: 'completed',
} as const

export interface HogFlowScheduleApi {
    readonly id: string
    /** iCalendar RRULE string (e.g. 'FREQ=DAILY;INTERVAL=1'). Must produce occurrences at most once per hour. */
    rrule: string
    /** ISO 8601 datetime the schedule starts from. */
    starts_at: string
    /**
     * IANA timezone for interpreting the RRULE (default 'UTC').
     * @maxLength 64
     */
    timezone?: string
    /** Variable value overrides merged with the workflow defaults on each run. */
    variables?: unknown
    /** active, paused, or completed (set once the RRULE's COUNT/UNTIL is exhausted).
     *
     * * `active` - Active
     * * `paused` - Paused
     * * `completed` - Completed */
    readonly status: HogFlowScheduleStatusEnumApi
    /**
     * Next scheduled fire time, computed by the scheduler.
     * @nullable
     */
    readonly next_run_at: string | null
    readonly created_at: string
    readonly updated_at: string
}

/**
 * Mixin for serializers to add user access control fields
 */
export interface HogFlowApi {
    readonly id: string
    /**
     * Workflow name.
     * @maxLength 400
     * @nullable
     */
    name?: string | null
    /** Optional description. */
    description?: string
    /**
     * Tags for organizing workflows, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly version: number
    /** draft (no execution), active (live), archived (disabled).
     *
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived */
    status?: HogFlowStateEnumApi
    /** Product surface that owns this workflow (e.g. `loops` for Desktop loops). Set only when creating a workflow, and never to `transactional_email_keys`: the email send API sets that one. Filter the list with `?origin_product=`.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    origin_product?: HogFlowOriginProductEnumApi | null
    /** What the workflow is: the surface that owns it (loop, broadcast, transactional email or push), else messaging when a live step sends email, SMS or push, else automation. */
    readonly kind: WorkflowKindEnumApi
    /** Channels the live steps send on: email, sms or push. Empty when no step sends a message. */
    readonly channels: readonly MessageChannelEnumApi[]
    /**
     * The record another product's entry point started this workflow from, as '<kind>:<id>'. Set only when creating a workflow. Filter the list with `?source_record=`.
     * @maxLength 255
     * @nullable
     * @pattern ^[a-z_]+:[A-Za-z0-9_-]+$
     */
    source_record?: string | null
    /**
     * The call-to-action impression this workflow started from. Set only when creating a workflow.
     * @nullable
     */
    entry_attempt_id?: string | null
    readonly created_at: string
    readonly created_by: UserBasicApi
    readonly updated_at: string
    readonly trigger: unknown
    /** Optional dedup/throttle on an already-matched trigger: {hash: <HogQL template>, ttl: <seconds, 60-94608000>, threshold?: <int>}. Without threshold: fire once per hash, then suppress repeats within ttl (hash '{person.id}' = once per person per ttl). With threshold N: fire once per N matches of the same hash — a sampler, the 1st then every Nth. Throttles an already-qualifying trigger; it doesn't decide who enters. Server compiles bytecode from hash; omit to disable. */
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal. filters: ARRAY of property conditions [{key, value, operator, type: event|person|group}]; events: event-based goals [{filters: {events: [...]}}]; window: how long after entry a conversion counts, as a duration string such as '7d' or '12h', maximum '365d'. Required for exit_on_conversion / exit_on_trigger_not_matched_or_conversion. bytecode compiled server-side. */
    conversion?: HogFlowConversionApi | null
    /** exit_only_at_end: only at exit node (default). exit_on_conversion: also on conversion (needs 'conversion'; silent no-op otherwise). exit_on_trigger_not_matched: also when trigger filter stops matching. exit_on_trigger_not_matched_or_conversion: both (needs 'conversion'). Only event and cohort triggers are re-checked, so on any other trigger these two are stored as exit_only_at_end and exit_on_conversion. A cohort trigger no longer matches once the person leaves the cohort (or rejoins it, for a 'left' trigger).
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Optional email pacing for deliverability: {count, period: 'minute' | 'hour'}. The email worker spreads this workflow's sends to stay under the limit; over-limit sends wait for capacity instead of failing. Null disables pacing. */
    email_sending_rate_limit?: HogFlowEmailSendingRateLimitApi | null
    /** Graph edges: [{from, to, type: 'continue'|'branch', index?}]. 'continue' = fall-through (sequential, or no-match path of conditional_branch). 'branch' requires 'index': matches config.conditions[index] on conditional_branch / wait_until_condition. Every non-exit action needs a reachable next action ('No next action found' otherwise). */
    edges?: HogFlowEdgeApi[]
    /** Ordered action nodes. Exactly one type='trigger' required. Typically one type='exit' too. */
    actions: HogFlowActionApi[]
    /** @nullable */
    readonly abort_action: string | null
    /** Workflow vars (key, type, default). Total <5KB. */
    variables?: HogFlowApiVariablesItem[]
    readonly billable_action_types: unknown
    /** Recurring schedules attached to this workflow (read-only here; manage via the schedules sub-resource). A batch/schedule workflow only fires when it's active AND has an active schedule. Empty for non-scheduled workflows. */
    readonly schedules: readonly HogFlowScheduleApi[]
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
    /** Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it with the publish endpoint or throw it away with discard_draft. */
    readonly draft: unknown
    /**
     * When the draft was last written; null when there's no staged draft. Pass this to publish (and as base_updated_at on further draft edits) so a concurrent editor's changes aren't clobbered — a mismatch returns 409.
     * @nullable
     */
    readonly draft_updated_at: string | null
    /**
     * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
     * @nullable
     */
    readonly action_redirects: HogFlowApiActionRedirects
    /**
     * When PostHog paused this workflow's email automatically because its spam complaint or hard bounce rate crossed a threshold. Null when sending is not paused. Read-only: only the resume_email_sending endpoint clears a pause, so a normal update or publish can't lift it.
     * @nullable
     */
    readonly email_sending_paused_at: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason: string
    /** Who paused it: "auto" for the deliverability detector, "staff" for PostHog staff. A staff pause can only be resumed by staff, so the resume endpoint refuses it. Empty when not paused. */
    readonly email_sending_paused_by: string
    /** True when only PostHog staff can lift the current pause: staff placed it, or it landed shortly after a resume, so another self-serve resume is not offered. False when not paused or when the resume endpoint would accept the caller. */
    readonly email_sending_pause_requires_support: boolean
    /**
     * When sending was last resumed. Every detector window starts after this, so resuming does not immediately re-trip on the feedback that caused the pause. Null if never paused.
     * @nullable
     */
    readonly email_sending_resumed_at: string | null
    /** Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run. */
    readonly last_run: HogFlowLastRunApi | null
    /** Problems with how the live workflow sends that the user must hear about. Empty when there are none. Relay each message to the user. */
    readonly warnings: readonly HogFlowWarningApi[]
}

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type HogFlowUpdateApiVariablesItem = { [key: string]: string }

/**
 * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
 * @nullable
 */
export type HogFlowUpdateApiActionRedirects = { [key: string]: string } | null

/**
 * Mixin for serializers to add user access control fields
 */
export interface HogFlowUpdateApi {
    readonly id: string
    /**
     * Workflow name.
     * @maxLength 400
     * @nullable
     */
    name?: string | null
    /** Optional description. */
    description?: string
    /**
     * Tags for organizing workflows, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly version: number
    /** draft (no execution), active (live), archived (disabled).
     *
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived */
    status?: HogFlowStateEnumApi
    /** Product surface that owns this workflow. This value cannot change after creation.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    readonly origin_product: HogFlowOriginProductEnumApi | null
    /** What the workflow is: the surface that owns it (loop, broadcast, transactional email or push), else messaging when a live step sends email, SMS or push, else automation. */
    readonly kind: WorkflowKindEnumApi
    /** Channels the live steps send on: email, sms or push. Empty when no step sends a message. */
    readonly channels: readonly MessageChannelEnumApi[]
    readonly created_at: string
    readonly created_by: UserBasicApi
    readonly updated_at: string
    readonly trigger: unknown
    /** Optional dedup/throttle on an already-matched trigger: {hash: <HogQL template>, ttl: <seconds, 60-94608000>, threshold?: <int>}. Without threshold: fire once per hash, then suppress repeats within ttl (hash '{person.id}' = once per person per ttl). With threshold N: fire once per N matches of the same hash — a sampler, the 1st then every Nth. Throttles an already-qualifying trigger; it doesn't decide who enters. Server compiles bytecode from hash; omit to disable. */
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal. filters: ARRAY of property conditions [{key, value, operator, type: event|person|group}]; events: event-based goals [{filters: {events: [...]}}]; window: how long after entry a conversion counts, as a duration string such as '7d' or '12h', maximum '365d'. Required for exit_on_conversion / exit_on_trigger_not_matched_or_conversion. bytecode compiled server-side. */
    conversion?: HogFlowConversionApi | null
    /** exit_only_at_end: only at exit node (default). exit_on_conversion: also on conversion (needs 'conversion'; silent no-op otherwise). exit_on_trigger_not_matched: also when trigger filter stops matching. exit_on_trigger_not_matched_or_conversion: both (needs 'conversion'). Only event and cohort triggers are re-checked, so on any other trigger these two are stored as exit_only_at_end and exit_on_conversion. A cohort trigger no longer matches once the person leaves the cohort (or rejoins it, for a 'left' trigger).
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Optional email pacing for deliverability: {count, period: 'minute' | 'hour'}. The email worker spreads this workflow's sends to stay under the limit; over-limit sends wait for capacity instead of failing. Null disables pacing. */
    email_sending_rate_limit?: HogFlowEmailSendingRateLimitApi | null
    /** Graph edges: [{from, to, type: 'continue'|'branch', index?}]. 'continue' = fall-through (sequential, or no-match path of conditional_branch). 'branch' requires 'index': matches config.conditions[index] on conditional_branch / wait_until_condition. Every non-exit action needs a reachable next action ('No next action found' otherwise). */
    edges?: HogFlowEdgeApi[]
    /** Ordered action nodes. Exactly one type='trigger' required. Typically one type='exit' too. */
    actions: HogFlowActionApi[]
    /** @nullable */
    readonly abort_action: string | null
    /** Workflow vars (key, type, default). Total <5KB. */
    variables?: HogFlowUpdateApiVariablesItem[]
    readonly billable_action_types: unknown
    /** Recurring schedules attached to this workflow (read-only here; manage via the schedules sub-resource). A batch/schedule workflow only fires when it's active AND has an active schedule. Empty for non-scheduled workflows. */
    readonly schedules: readonly HogFlowScheduleApi[]
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
    /** Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it with the publish endpoint or throw it away with discard_draft. */
    readonly draft: unknown
    /**
     * When the draft was last written; null when there's no staged draft. Pass this to publish (and as base_updated_at on further draft edits) so a concurrent editor's changes aren't clobbered — a mismatch returns 409.
     * @nullable
     */
    readonly draft_updated_at: string | null
    /**
     * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
     * @nullable
     */
    readonly action_redirects: HogFlowUpdateApiActionRedirects
    /**
     * When PostHog paused this workflow's email automatically because its spam complaint or hard bounce rate crossed a threshold. Null when sending is not paused. Read-only: only the resume_email_sending endpoint clears a pause, so a normal update or publish can't lift it.
     * @nullable
     */
    readonly email_sending_paused_at: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason: string
    /** Who paused it: "auto" for the deliverability detector, "staff" for PostHog staff. A staff pause can only be resumed by staff, so the resume endpoint refuses it. Empty when not paused. */
    readonly email_sending_paused_by: string
    /** True when only PostHog staff can lift the current pause: staff placed it, or it landed shortly after a resume, so another self-serve resume is not offered. False when not paused or when the resume endpoint would accept the caller. */
    readonly email_sending_pause_requires_support: boolean
    /**
     * When sending was last resumed. Every detector window starts after this, so resuming does not immediately re-trip on the feedback that caused the pause. Null if never paused.
     * @nullable
     */
    readonly email_sending_resumed_at: string | null
    /** Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run. */
    readonly last_run: HogFlowLastRunApi | null
    /** Problems with how the live workflow sends that the user must hear about. Empty when there are none. Relay each message to the user. */
    readonly warnings: readonly HogFlowWarningApi[]
}

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type PatchedHogFlowUpdateApiVariablesItem = { [key: string]: string }

/**
 * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
 * @nullable
 */
export type PatchedHogFlowUpdateApiActionRedirects = { [key: string]: string } | null

/**
 * Mixin for serializers to add user access control fields
 */
export interface PatchedHogFlowUpdateApi {
    readonly id?: string
    /**
     * Workflow name.
     * @maxLength 400
     * @nullable
     */
    name?: string | null
    /** Optional description. */
    description?: string
    /**
     * Tags for organizing workflows, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly version?: number
    /** draft (no execution), active (live), archived (disabled).
     *
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived */
    status?: HogFlowStateEnumApi
    /** Product surface that owns this workflow. This value cannot change after creation.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    readonly origin_product?: HogFlowOriginProductEnumApi | null
    /** What the workflow is: the surface that owns it (loop, broadcast, transactional email or push), else messaging when a live step sends email, SMS or push, else automation. */
    readonly kind?: WorkflowKindEnumApi
    /** Channels the live steps send on: email, sms or push. Empty when no step sends a message. */
    readonly channels?: readonly MessageChannelEnumApi[]
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    readonly updated_at?: string
    readonly trigger?: unknown
    /** Optional dedup/throttle on an already-matched trigger: {hash: <HogQL template>, ttl: <seconds, 60-94608000>, threshold?: <int>}. Without threshold: fire once per hash, then suppress repeats within ttl (hash '{person.id}' = once per person per ttl). With threshold N: fire once per N matches of the same hash — a sampler, the 1st then every Nth. Throttles an already-qualifying trigger; it doesn't decide who enters. Server compiles bytecode from hash; omit to disable. */
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal. filters: ARRAY of property conditions [{key, value, operator, type: event|person|group}]; events: event-based goals [{filters: {events: [...]}}]; window: how long after entry a conversion counts, as a duration string such as '7d' or '12h', maximum '365d'. Required for exit_on_conversion / exit_on_trigger_not_matched_or_conversion. bytecode compiled server-side. */
    conversion?: HogFlowConversionApi | null
    /** exit_only_at_end: only at exit node (default). exit_on_conversion: also on conversion (needs 'conversion'; silent no-op otherwise). exit_on_trigger_not_matched: also when trigger filter stops matching. exit_on_trigger_not_matched_or_conversion: both (needs 'conversion'). Only event and cohort triggers are re-checked, so on any other trigger these two are stored as exit_only_at_end and exit_on_conversion. A cohort trigger no longer matches once the person leaves the cohort (or rejoins it, for a 'left' trigger).
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Optional email pacing for deliverability: {count, period: 'minute' | 'hour'}. The email worker spreads this workflow's sends to stay under the limit; over-limit sends wait for capacity instead of failing. Null disables pacing. */
    email_sending_rate_limit?: HogFlowEmailSendingRateLimitApi | null
    /** Graph edges: [{from, to, type: 'continue'|'branch', index?}]. 'continue' = fall-through (sequential, or no-match path of conditional_branch). 'branch' requires 'index': matches config.conditions[index] on conditional_branch / wait_until_condition. Every non-exit action needs a reachable next action ('No next action found' otherwise). */
    edges?: HogFlowEdgeApi[]
    /** Ordered action nodes. Exactly one type='trigger' required. Typically one type='exit' too. */
    actions?: HogFlowActionApi[]
    /** @nullable */
    readonly abort_action?: string | null
    /** Workflow vars (key, type, default). Total <5KB. */
    variables?: PatchedHogFlowUpdateApiVariablesItem[]
    readonly billable_action_types?: unknown
    /** Recurring schedules attached to this workflow (read-only here; manage via the schedules sub-resource). A batch/schedule workflow only fires when it's active AND has an active schedule. Empty for non-scheduled workflows. */
    readonly schedules?: readonly HogFlowScheduleApi[]
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level?: string | null
    /** Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it with the publish endpoint or throw it away with discard_draft. */
    readonly draft?: unknown
    /**
     * When the draft was last written; null when there's no staged draft. Pass this to publish (and as base_updated_at on further draft edits) so a concurrent editor's changes aren't clobbered — a mismatch returns 409.
     * @nullable
     */
    readonly draft_updated_at?: string | null
    /**
     * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
     * @nullable
     */
    readonly action_redirects?: PatchedHogFlowUpdateApiActionRedirects
    /**
     * When PostHog paused this workflow's email automatically because its spam complaint or hard bounce rate crossed a threshold. Null when sending is not paused. Read-only: only the resume_email_sending endpoint clears a pause, so a normal update or publish can't lift it.
     * @nullable
     */
    readonly email_sending_paused_at?: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason?: string
    /** Who paused it: "auto" for the deliverability detector, "staff" for PostHog staff. A staff pause can only be resumed by staff, so the resume endpoint refuses it. Empty when not paused. */
    readonly email_sending_paused_by?: string
    /** True when only PostHog staff can lift the current pause: staff placed it, or it landed shortly after a resume, so another self-serve resume is not offered. False when not paused or when the resume endpoint would accept the caller. */
    readonly email_sending_pause_requires_support?: boolean
    /**
     * When sending was last resumed. Every detector window starts after this, so resuming does not immediately re-trip on the feedback that caused the pause. Null if never paused.
     * @nullable
     */
    readonly email_sending_resumed_at?: string | null
    /** Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run. */
    readonly last_run?: HogFlowLastRunApi | null
    /** Problems with how the live workflow sends that the user must hear about. Empty when there are none. Relay each message to the user. */
    readonly warnings?: readonly HogFlowWarningApi[]
}

/**
 * * `update_content` - update_content
 * * `update_column` - update_column
 * * `update_row` - update_row
 * * `update_body` - update_body
 * * `add_content` - add_content
 * * `remove_content` - remove_content
 * * `move_content` - move_content
 * * `add_row` - add_row
 * * `remove_row` - remove_row
 */
export type EmailTemplateDesignOperationEnumApi =
    (typeof EmailTemplateDesignOperationEnumApi)[keyof typeof EmailTemplateDesignOperationEnumApi]

export const EmailTemplateDesignOperationEnumApi = {
    UpdateContent: 'update_content',
    UpdateColumn: 'update_column',
    UpdateRow: 'update_row',
    UpdateBody: 'update_body',
    AddContent: 'add_content',
    RemoveContent: 'remove_content',
    MoveContent: 'move_content',
    AddRow: 'add_row',
    RemoveRow: 'remove_row',
} as const

export interface DesignOperationApi {
    /** Design edit. update_content {id, patch}: deep-merge patch into the content block's fields (a null leaf deletes that key) — the surgical path, e.g. change just values.text. update_row / update_column {id, patch} and update_body {patch}: same deep-merge for row/column/body-level settings. add_content {column_id, content, index?}: insert a content block into a column (id and Unlayer numbering are filled in for you). remove_content {id} / move_content {id, column_id, index?}: delete or relocate a block. add_row {row, index?} / remove_row {id}: add or delete a row.
     *
     * * `update_content` - update_content
     * * `update_column` - update_column
     * * `update_row` - update_row
     * * `update_body` - update_body
     * * `add_content` - add_content
     * * `remove_content` - remove_content
     * * `move_content` - move_content
     * * `add_row` - add_row
     * * `remove_row` - remove_row */
    op: EmailTemplateDesignOperationEnumApi
    /** Target node id. Required for update_content/column/row, remove_content, remove_row, move_content. */
    id?: string
    /** Target column id. Required for add_content and move_content. */
    column_id?: string
    /** update_* only. Partial fields deep-merged into the existing node; a null leaf deletes that key. e.g. {values: {text: '<p>Hi</p>'}} changes only the block's text. */
    patch?: unknown
    /** add_content only. A content block {type, values: {...}}; omit id and values._meta — they're assigned server-side. type is one of text, heading, button, image, divider, html, etc. */
    content?: unknown
    /** add_row only. A full row {cells, columns: [{contents: [...], values}], values}; ids and Unlayer numbering are assigned server-side for the row and everything nested in it. */
    row?: unknown
    /** add_*\/move_content only. 0-based insert position; omit to append to the end. */
    index?: number
}

/**
 * * `sandbox` - sandbox
 * * `own` - own
 */
export type EmailStepSenderEnumApi = (typeof EmailStepSenderEnumApi)[keyof typeof EmailStepSenderEnumApi]

export const EmailStepSenderEnumApi = {
    Sandbox: 'sandbox',
    Own: 'own',
} as const

export interface PatchedHogFlowActionEmailUpdateApi {
    /** Optimistic concurrency: the updated_at (or draft_updated_at) last loaded. If the stored workflow is newer, the patch is rejected with 409 instead of clobbering a concurrent edit. */
    base_updated_at?: string
    /** Ordered design edits applied atomically to this step's email design - the same operations as the email template patch. The result is re-rendered to HTML server-side, so the sent email always matches the patched design. */
    operations?: DesignOperationApi[]
    /** Partial email fields deep-merged into the step's email (a null leaf deletes the key): subject, preheader, text, to, from, replyTo, cc, bcc. The sender is from: {integrationId, email?, name?}, where email and name are optional templated overrides resolved per invocation; the address must resolve to the selected sender's verified domain or the send fails. A PostHog test sender step (type email_sandbox) takes only subject, preheader, text and to. The design is edited via operations, and html is always re-rendered from it. */
    email_patch?: unknown
    /** Switch the step's sender. 'sandbox' moves it to the PostHog test sender, which sends only to verified members of the organization and needs no verified domain; it is set up for the project on first use. 'own' moves a PostHog test sender step back to one of the project's verified senders, named in email_patch.from.integrationId. The step keeps its id, recipient, content and category.
     *
     * * `sandbox` - sandbox
     * * `own` - own */
    sender?: EmailStepSenderEnumApi
    /** With sender 'sandbox': drop the settings the PostHog test sender can't keep (custom from address or name, several senders, replyTo, cc, bcc, turned-off tracking, turned-off run_link_tag_enabled, UTM tags). Without it, the switch is refused and the error lists them, so confirm with the user before setting it. */
    drop_own_sender_settings?: boolean
}

export interface MessageAssetApi {
    /** The workflow run this email was sent in. */
    invocation_id: string
    /** The email step (action node) within the workflow that sent this email. */
    action_id: string
    /** The workflow id that sent this email — used to navigate from a person's Emails tab back into the originating workflow. */
    function_id: string
    /** Human-readable workflow name for display. Empty when the workflow has been deleted; clients should fall back to function_id in that case. */
    function_name: string
    /** The batch run this email belongs to, for batch-triggered workflows. Empty for event-triggered runs. */
    parent_run_id: string
    /** Message channel this asset was sent on: 'email' or 'push'. The per-person endpoints return one channel each. */
    kind: string
    /** The recipient's distinct_id. */
    distinct_id: string
    /** The recipient's person UUID, if resolved. */
    person_id: string
    /** Who the message went to: the email address for 'email', or the recipient's distinct ID for 'push'. */
    recipient: string
    /** The email subject line, or the push notification title. */
    subject: string
    /** Delivery status at capture time. Currently always 'sent' - only delivered messages are captured. */
    status: string
    /** When the message was sent. */
    sent_at: string
}

/**
 * * `waiting` - Waiting
 * * `queued` - Queued
 * * `active` - Active
 * * `completed` - Completed
 * * `partially_failed` - Partially failed
 * * `cancelled` - Cancelled
 * * `failed` - Failed
 */
export type HogFlowBatchJobStateEnumApi = (typeof HogFlowBatchJobStateEnumApi)[keyof typeof HogFlowBatchJobStateEnumApi]

export const HogFlowBatchJobStateEnumApi = {
    Waiting: 'waiting',
    Queued: 'queued',
    Active: 'active',
    Completed: 'completed',
    PartiallyFailed: 'partially_failed',
    Cancelled: 'cancelled',
    Failed: 'failed',
} as const

export interface HogFlowBatchJobApi {
    /** ID of the batch run. */
    readonly id: string
    /** Status of the batch run. waiting: the audience's cohort is still calculating. queued and active: the run is enrolling its audience. completed: the whole audience was enrolled. When every enrolled person's run has ended, or a day after the run completed, PostHog checks for errored sends. A completed run stays completed when no send errored, becomes partially_failed when some sends errored, and becomes failed when every send errored. failed also means the run could not enroll its audience. cancelled: someone stopped the run. A send errors when its step throws, for example on a template that does not render. Provider failures such as bounces are not errored sends; read them from the run's metrics.
     *
     * * `waiting` - Waiting
     * * `queued` - Queued
     * * `active` - Active
     * * `completed` - Completed
     * * `partially_failed` - Partially failed
     * * `cancelled` - Cancelled
     * * `failed` - Failed */
    status?: HogFlowBatchJobStateEnumApi
    /** ID of the workflow this batch run belongs to. */
    hog_flow: string
    /** Audience snapshot the run fanned out to, taken from the workflow's batch trigger filters. */
    readonly filters: unknown
    /** Variable value overrides applied to this run. */
    variables?: unknown
    /** When the batch run was created. */
    readonly created_at: string
    /** User who started the batch run. */
    readonly created_by: UserBasicApi
    /** When the batch run was last updated. */
    readonly updated_at: string
}

/**
 * Response from the batch job cancel endpoint. Stopping is asynchronous: this call flags the
 * run's audience fan-out and its in-flight child runs, and the workflow workers terminate
 * them shortly after. Messages already sent are not recalled.
 */
export interface HogFlowBatchJobCancelResponseApi {
    /** The batch run's status after this request. 'cancelled' once every in-flight run is flagged; a completion that raced the stop wins and is reported instead.
     *
     * * `waiting` - Waiting
     * * `queued` - Queued
     * * `active` - Active
     * * `completed` - Completed
     * * `partially_failed` - Partially failed
     * * `cancelled` - Cancelled
     * * `failed` - Failed */
    status: HogFlowBatchJobStateEnumApi
    /** In-flight runs newly flagged for cancellation by this request. */
    marked: number
    /** In-flight runs of this batch not yet flagged. Non-zero on very large runs; call again. */
    remaining: number
    /** True when no in-flight runs of this batch remain unflagged. */
    done: boolean
}

export interface HogFlowConvertedToBroadcastApi {
    /** Id of the workflow that is now a broadcast. */
    readonly id: string
    /** The product that now owns the workflow. Always `broadcasts`.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    readonly origin_product: HogFlowOriginProductEnumApi
}

/**
 * * `update_action` - update_action
 * * `add_action` - add_action
 * * `remove_action` - remove_action
 * * `add_edge` - add_edge
 * * `remove_edge` - remove_edge
 * * `replace_action_edges` - replace_action_edges
 */
export type HogFlowGraphOperationOpEnumApi =
    (typeof HogFlowGraphOperationOpEnumApi)[keyof typeof HogFlowGraphOperationOpEnumApi]

export const HogFlowGraphOperationOpEnumApi = {
    UpdateAction: 'update_action',
    AddAction: 'add_action',
    RemoveAction: 'remove_action',
    AddEdge: 'add_edge',
    RemoveEdge: 'remove_edge',
    ReplaceActionEdges: 'replace_action_edges',
} as const

export interface HogFlowGraphOperationApi {
    /** Graph edit. update_action {id, patch}: deep-merge patch into the action's fields (a null leaf deletes that key) — the surgical path for tweaking one config value. add_action {action, edges?}: append a full action node, optionally wiring its edges in the same op. remove_action {id}: delete a node and reconnect its incoming edges to its first outgoer. add_edge {edge} / remove_edge {edge}: add or delete one edge. replace_action_edges {id, edges}: replace this action's outgoing edges with the given set (use when adding/removing branch conditions); incoming edges are left intact.
     *
     * * `update_action` - update_action
     * * `add_action` - add_action
     * * `remove_action` - remove_action
     * * `add_edge` - add_edge
     * * `remove_edge` - remove_edge
     * * `replace_action_edges` - replace_action_edges */
    op: HogFlowGraphOperationOpEnumApi
    /** Action id. Required for update_action, remove_action, replace_action_edges. */
    id?: string
    /** update_action only. Partial action fields, deep-merged into the existing action; a null leaf deletes that key. e.g. {config: {inputs: {subject: {value: 'Hi'}}}} changes only that input. */
    patch?: unknown
    /** add_action only. A full action node {id, name, type, config, ...}; same shape as in actions. */
    action?: unknown
    /** add_edge / remove_edge only. The edge {from, to, type, index?}. */
    edge?: HogFlowEdgeApi
    /** replace_action_edges: the complete set of the action's outgoing edges (incoming edges are preserved). add_action: optional edges to wire the new node in the same op. */
    edges?: HogFlowEdgeApi[]
}

export interface PatchedHogFlowGraphUpdateApi {
    /** Optimistic concurrency: the updated_at (or draft_updated_at) last loaded. If the stored graph is newer, the patch is rejected with 409 instead of clobbering a concurrent edit. */
    base_updated_at?: string
    /** Ordered graph edits applied atomically to a draft workflow: the stored graph is read, the ops are applied in order, the result is fully validated, and it's saved only if valid — otherwise the workflow is unchanged. Reference nodes/edges by id so you never resend the whole graph. The full updated workflow is returned. */
    operations?: HogFlowGraphOperationApi[]
}

/**
 * In-flight runs keyed by the id of the step they are on. Null when the count is unavailable.
 * @nullable
 */
export type HogFlowInFlightApiByAction = { [key: string]: number } | null

export interface HogFlowInFlightApi {
    /**
     * About how many runs are in flight (parked on a delay or wait, or executing). Null when the count is unavailable.
     * @nullable
     */
    count: number | null
    /**
     * In-flight runs keyed by the id of the step they are on. Null when the count is unavailable.
     * @nullable
     */
    by_action: HogFlowInFlightApiByAction
    /**
     * In-flight runs whose current step could not be read. Null when the count is unavailable.
     * @nullable
     */
    position_unknown: number | null
}

export interface HogInvocationResultApi {
    invocation_id: string
    status: string
    error_kind: string
    error_message: string
    distinct_id: string
    person_id: string
    scheduled_at: string
    /** @nullable */
    started_at: string | null
    /** @nullable */
    finished_at: string | null
    /** @nullable */
    duration_ms: number | null
    attempts: number
    is_retry: boolean
}

/**
 * The triggering payload (event/person/groups) the run executed against, as a JSON object.
 */
export type HogInvocationResultDetailApiInvocationGlobals = { [key: string]: unknown }

export interface HogInvocationResultDetailApi {
    /** The triggering payload (event/person/groups) the run executed against, as a JSON object. */
    invocation_globals: HogInvocationResultDetailApiInvocationGlobals
    invocation_id: string
    status: string
    error_kind: string
    error_message: string
    distinct_id: string
    person_id: string
    scheduled_at: string
    /** @nullable */
    started_at: string | null
    /** @nullable */
    finished_at: string | null
    /** @nullable */
    duration_ms: number | null
    attempts: number
    is_retry: boolean
}

export interface HogInvocationResultsCountApi {
    /** Number of invocations matching the filters, without the list endpoint's 500-row cap. */
    count: number
}

/**
 * Test trigger payload, typically {event, person, groups}. Shape it like the trigger's real payload: an event matching the trigger filters for event triggers, or for an internal-event trigger an event named in its filters.events (e.g. $slack_message_received with Slack properties like channel, user, text, ts) and no person.
 */
export type HogFlowInvocationApiGlobals = { [key: string]: unknown }

/**
 * Variable: {key, type: string|number|boolean, default}.
 */
export type HogFlowTestConfigurationApiVariablesItem = { [key: string]: string }

/**
 * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
 * @nullable
 */
export type HogFlowTestConfigurationApiActionRedirects = { [key: string]: string } | null

/**
 * Mixin for serializers to add user access control fields
 */
export interface HogFlowTestConfigurationApi {
    readonly id: string
    /**
     * Workflow name.
     * @maxLength 400
     * @nullable
     */
    name?: string | null
    /** Optional description. */
    description?: string
    /**
     * Tags for organizing workflows, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly version: number
    /** draft (no execution), active (live), archived (disabled).
     *
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived */
    status?: HogFlowStateEnumApi
    /** Product surface that owns this workflow (e.g. `loops` for Desktop loops). Set only when creating a workflow, and never to `transactional_email_keys`: the email send API sets that one. Filter the list with `?origin_product=`.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    origin_product?: HogFlowOriginProductEnumApi | null
    /**
     * The record another product's entry point started this workflow from, as '<kind>:<id>'. Set only when creating a workflow. Filter the list with `?source_record=`.
     * @maxLength 255
     * @nullable
     * @pattern ^[a-z_]+:[A-Za-z0-9_-]+$
     */
    source_record?: string | null
    readonly created_at: string
    readonly created_by: UserBasicApi
    readonly updated_at: string
    readonly trigger: unknown
    /** Optional dedup/throttle on an already-matched trigger: {hash: <HogQL template>, ttl: <seconds, 60-94608000>, threshold?: <int>}. Without threshold: fire once per hash, then suppress repeats within ttl (hash '{person.id}' = once per person per ttl). With threshold N: fire once per N matches of the same hash — a sampler, the 1st then every Nth. Throttles an already-qualifying trigger; it doesn't decide who enters. Server compiles bytecode from hash; omit to disable. */
    trigger_masking?: HogFlowMaskingApi | null
    /** Conversion goal. filters: ARRAY of property conditions [{key, value, operator, type: event|person|group}]; events: event-based goals [{filters: {events: [...]}}]; window: how long after entry a conversion counts, as a duration string such as '7d' or '12h', maximum '365d'. Required for exit_on_conversion / exit_on_trigger_not_matched_or_conversion. bytecode compiled server-side. */
    conversion?: HogFlowConversionApi | null
    /** exit_only_at_end: only at exit node (default). exit_on_conversion: also on conversion (needs 'conversion'; silent no-op otherwise). exit_on_trigger_not_matched: also when trigger filter stops matching. exit_on_trigger_not_matched_or_conversion: both (needs 'conversion'). Only event and cohort triggers are re-checked, so on any other trigger these two are stored as exit_only_at_end and exit_on_conversion. A cohort trigger no longer matches once the person leaves the cohort (or rejoins it, for a 'left' trigger).
     *
     * * `exit_on_conversion` - Conversion
     * * `exit_on_trigger_not_matched` - Trigger Not Matched
     * * `exit_on_trigger_not_matched_or_conversion` - Trigger Not Matched Or Conversion
     * * `exit_only_at_end` - Only At End */
    exit_condition?: ExitConditionEnumApi
    /** Optional email pacing for deliverability: {count, period: 'minute' | 'hour'}. The email worker spreads this workflow's sends to stay under the limit; over-limit sends wait for capacity instead of failing. Null disables pacing. */
    email_sending_rate_limit?: HogFlowEmailSendingRateLimitApi | null
    /** Graph edges: [{from, to, type: 'continue'|'branch', index?}]. 'continue' = fall-through (sequential, or no-match path of conditional_branch). 'branch' requires 'index': matches config.conditions[index] on conditional_branch / wait_until_condition. Every non-exit action needs a reachable next action ('No next action found' otherwise). */
    edges?: HogFlowEdgeApi[]
    /** Ordered action nodes. Exactly one type='trigger' required. Typically one type='exit' too. */
    actions: HogFlowActionApi[]
    /** @nullable */
    readonly abort_action: string | null
    /** Workflow vars (key, type, default). Total <5KB. */
    variables?: HogFlowTestConfigurationApiVariablesItem[]
    readonly billable_action_types: unknown
    /** Recurring schedules attached to this workflow (read-only here; manage via the schedules sub-resource). A batch/schedule workflow only fires when it's active AND has an active schedule. Empty for non-scheduled workflows. */
    readonly schedules: readonly HogFlowScheduleApi[]
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
    /** Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it with the publish endpoint or throw it away with discard_draft. */
    readonly draft: unknown
    /**
     * When the draft was last written; null when there's no staged draft. Pass this to publish (and as base_updated_at on further draft edits) so a concurrent editor's changes aren't clobbered — a mismatch returns 409.
     * @nullable
     */
    readonly draft_updated_at: string | null
    /**
     * Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step continue at its surviving successor instead of exiting. Null when no live deletions have occurred.
     * @nullable
     */
    readonly action_redirects: HogFlowTestConfigurationApiActionRedirects
    /**
     * When PostHog paused this workflow's email automatically because its spam complaint or hard bounce rate crossed a threshold. Null when sending is not paused. Read-only: only the resume_email_sending endpoint clears a pause, so a normal update or publish can't lift it.
     * @nullable
     */
    readonly email_sending_paused_at: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason: string
    /** Who paused it: "auto" for the deliverability detector, "staff" for PostHog staff. A staff pause can only be resumed by staff, so the resume endpoint refuses it. Empty when not paused. */
    readonly email_sending_paused_by: string
    /** True when only PostHog staff can lift the current pause: staff placed it, or it landed shortly after a resume, so another self-serve resume is not offered. False when not paused or when the resume endpoint would accept the caller. */
    readonly email_sending_pause_requires_support: boolean
    /**
     * When sending was last resumed. Every detector window starts after this, so resuming does not immediately re-trip on the feedback that caused the pause. Null if never paused.
     * @nullable
     */
    readonly email_sending_resumed_at: string | null
    /** Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run. */
    readonly last_run: HogFlowLastRunApi | null
}

export interface HogFlowInvocationApi {
    /** Optional override; omit to use saved definition. */
    configuration?: HogFlowTestConfigurationApi
    /** Test trigger payload, typically {event, person, groups}. Shape it like the trigger's real payload: an event matching the trigger filters for event triggers, or for an internal-event trigger an event named in its filters.events (e.g. $slack_message_received with Slack properties like channel, user, text, ts) and no person. */
    globals?: HogFlowInvocationApiGlobals
    /** True (default) mocks HTTP/email/SMS. False fires real side effects. */
    mock_async_functions?: boolean
    /** Start execution from this action ID instead of the trigger. Each test run executes a single node and returns the next action id. */
    current_action_id?: string
    /** The saved message template this test sends. Needs current_action_id to name a PostHog test sender step in the configuration of the request, so it can't be combined with use_draft. The test is refused when the template is protected (sensitive), or when it is transactional and in a marketing category. The step sends in the template's saved message category, as transactional for a transactional template, whatever category the step names. */
    message_template_id?: string
    /** Test the workflow's staged draft instead of its live config. Set this only when workflows-get returns a non-null 'draft'; it can't be combined with an explicit configuration override. */
    use_draft?: boolean
}

/**
 * Cancel in-flight invocations of a workflow. Provide exactly one selector.
 */
export interface HogInvocationCancelRequestApi {
    /**
     * Cancel these specific invocations. Capped at 10000 per request. Invocations that already finished are skipped rather than failing the request.
     * @minItems 1
     * @maxItems 10000
     */
    invocation_ids?: string[]
    /** Cancel every in-flight invocation of this workflow, including parked delays and waits. */
    all?: boolean
}

/**
 * Response from the cancel endpoint. Cancellation is asynchronous: this call flags runs, and
 * the workflow workers terminate them shortly after (immediately for parked runs, at the next
 * step boundary for runs mid-execution). A run stays 'running' in listings until that happens.
 */
export interface HogInvocationCancelResponseApi {
    /** In-flight runs newly flagged for cancellation by this request. */
    marked: number
    /** Matching in-flight runs not yet flagged. Non-zero on very large workflows; call again. */
    remaining: number
    /** True when no matching in-flight runs remain unflagged. */
    done: boolean
}

export interface AppMetricSeriesApi {
    name: string
    values: number[]
}

export interface AppMetricsResponseApi {
    labels: string[]
    series: AppMetricSeriesApi[]
}

export type AppMetricsTotalsResponseApiTotals = { [key: string]: number }

export interface AppMetricsTotalsResponseApi {
    totals: AppMetricsTotalsResponseApiTotals
}

/**
 * * `running` - Running
 * * `paused_by_user` - Paused By User
 * * `paused_by_system` - Paused By System
 * * `dry_run` - Dry Run
 * * `not_running` - Not Running
 */
export type SuggestionsScoutStatusEnumApi =
    (typeof SuggestionsScoutStatusEnumApi)[keyof typeof SuggestionsScoutStatusEnumApi]

export const SuggestionsScoutStatusEnumApi = {
    Running: 'running',
    PausedByUser: 'paused_by_user',
    PausedBySystem: 'paused_by_system',
    DryRun: 'dry_run',
    NotRunning: 'not_running',
} as const

export interface SuggestionsSampleApi {
    /** Whether an email step of the live version has enough sends, over enough time, for PostHog to judge it. Only tracked sends count unless `reads_conversion` is true. */
    readonly reached: boolean
    /** Tracked sends (sends with open tracking on) from the live version's busiest email step in the last 7 days. */
    readonly tracked_sends: number
    /** All sends, with open tracking on or off, from the live version's busiest email step in the last 7 days. */
    readonly sends: number
    /** Whether PostHog can read this workflow's conversion goal. When true, sends without open tracking count toward `required_sends` too, because suggestions can aim at conversion instead of opens. */
    readonly reads_conversion: boolean
    /** Sends an email step needs before PostHog judges it: tracked sends, or all sends when `reads_conversion` is true. */
    readonly required_sends: number
    /** When the live version was published. PostHog waits 48 hours before judging it. */
    readonly version_live_since: string
}

export interface SuggestionsScheduleApi {
    /**
     * Roughly when the project's suggestions scout last checked its workflows. Null before its first check.
     * @nullable
     */
    readonly last_checked_at: string | null
    /**
     * Roughly when the scout checks next. Null before its first check, or when a custom schedule or a backoff decides it.
     * @nullable
     */
    readonly next_check_at: string | null
}

export interface HogFlowOptimizationApi {
    /** Whether PostHog may suggest changes to this workflow. */
    enabled: boolean
    /** Whether the project's suggestions scout runs. A paused scout files no suggestions, even for workflows that have suggestions on. A scout in dry run runs but files nothing until someone turns on writing to the inbox in its scout settings.
     *
     * * `running` - Running
     * * `paused_by_user` - Paused By User
     * * `paused_by_system` - Paused By System
     * * `dry_run` - Dry Run
     * * `not_running` - Not Running */
    readonly scout_status: SuggestionsScoutStatusEnumApi
    /** How close the live version is to the sample PostHog needs before it suggests anything. Null while suggestions are on but the scout is not running, or when the workflow has no email step. */
    readonly sample: SuggestionsSampleApi | null
    /** When the project's suggestions scout last checked and checks next. Null unless the scout is running. */
    readonly schedule: SuggestionsScheduleApi | null
}

/**
 * * `suggested` - Suggested
 * * `approved` - Approved
 * * `rejected` - Rejected
 * * `applied` - Applied
 */
export type WorkflowProposalStatusEnumApi =
    (typeof WorkflowProposalStatusEnumApi)[keyof typeof WorkflowProposalStatusEnumApi]

export const WorkflowProposalStatusEnumApi = {
    Suggested: 'suggested',
    Approved: 'approved',
    Rejected: 'rejected',
    Applied: 'applied',
} as const

/**
 * Only the content fields the proposal changes. Valid keys: actions, edges, trigger_masking, conversion, exit_condition, email_sending_rate_limit, variables. Each value has the same shape as on the workflow itself.
 */
export type WorkflowProposalApiContent = { [key: string]: unknown }

/**
 * The numbers behind the proposal, read back by name. Five keys are required: `metric`, the metric name; `current_value`, its value as a number (a rate as a fraction, 0.0865, never a string); `unit`, either `rate` or `count`, since 1.0 is either every message or one of them; `n`, the denominator that value was computed over; and `guardrails`, a list of {metric, value, n, unit} counter-metrics read over the same window, empty only if none apply. PostHog then reads the step's own metrics at `base_version` when the suggestion is filed and stores them under `measured`; the page shows that reading and flags a disagreement with yours. Also conventional: target_value, window (a relative one such as `-7d`, or an ISO 8601 interval `start/end` with offsets, which PostHog reads back exactly), query, app_source_id. A rate with no denominator lets a reviewer mistake noise for a result, a target with no counter-metrics hides a change that lifts one number by harming another, and a number under a key of your own reads to a person as no evidence at all.
 */
export type WorkflowProposalApiEvidence = { [key: string]: unknown }

export interface WorkflowProposalApi {
    readonly id: string
    /** Short summary of the proposed change. */
    readonly title: string
    /** Why the producer thinks this change is worth making. */
    readonly rationale: string
    /** Only the content fields the proposal changes. Valid keys: actions, edges, trigger_masking, conversion, exit_condition, email_sending_rate_limit, variables. Each value has the same shape as on the workflow itself. */
    readonly content: WorkflowProposalApiContent
    /** The numbers behind the proposal, read back by name. Five keys are required: `metric`, the metric name; `current_value`, its value as a number (a rate as a fraction, 0.0865, never a string); `unit`, either `rate` or `count`, since 1.0 is either every message or one of them; `n`, the denominator that value was computed over; and `guardrails`, a list of {metric, value, n, unit} counter-metrics read over the same window, empty only if none apply. PostHog then reads the step's own metrics at `base_version` when the suggestion is filed and stores them under `measured`; the page shows that reading and flags a disagreement with yours. Also conventional: target_value, window (a relative one such as `-7d`, or an ISO 8601 interval `start/end` with offsets, which PostHog reads back exactly), query, app_source_id. A rate with no denominator lets a reviewer mistake noise for a result, a target with no counter-metrics hides a change that lifts one number by harming another, and a number under a key of your own reads to a person as no evidence at all. */
    readonly evidence: WorkflowProposalApiEvidence
    /**
     * The workflow step this is about. Set for a change to one step: the evidence and the outcome then read that step's metrics, so a change to one email in a sequence is not measured against the rest. Null only for a change that spans the workflow, such as its exit condition or a step being taken out, which is measured on the workflow's own numbers.
     * @nullable
     */
    readonly step_id: string | null
    /** Live workflow version this was authored against. Approving compares the steps and fields this changes against that version to tell whether somebody else already changed them. */
    readonly base_version: number
    /** Whether approving this would undo an edit made since it was proposed. False while the workflow only changed elsewhere, because approving merges only what the proposal changes. */
    readonly is_stale: boolean
    readonly status: WorkflowProposalStatusEnumApi
    /**
     * Stable id of the producing agent run or finding, e.g. 'run:<run id>:finding:<finding id>'.
     * @nullable
     */
    readonly source_id: string | null
    readonly created_at: string
    /** @nullable */
    readonly resolved_at: string | null
    readonly resolved_by: UserBasicApi | null
    /**
     * Workflow version the approved change went live as.
     * @nullable
     */
    readonly applied_version: number | null
    /** Why the person who rejected this suggestion rejected it, or empty when they gave no reason. */
    readonly rejection_reason: string
}

export interface PaginatedWorkflowProposalListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: WorkflowProposalApi[]
}

/**
 * Only the workflow content fields this proposal changes. Approving merges them over the live content to build the staged draft, so unrelated parts of the workflow stay as they are. In `actions`, send each step you change with its `id` and only the fields you change; they merge into the live step, and a null field deletes it.
 */
export type WorkflowProposalCreateApiContent = { [key: string]: unknown }

/**
 * The metric numbers behind the proposal, so a human can judge it without re-deriving them.
 */
export type WorkflowProposalCreateApiEvidence = { [key: string]: unknown }

export interface WorkflowProposalCreateApi {
    /**
     * Short summary of the proposed change.
     * @maxLength 200
     */
    title: string
    /** Why this change is worth making, in prose a human reads. */
    rationale: string
    /** Only the workflow content fields this proposal changes. Approving merges them over the live content to build the staged draft, so unrelated parts of the workflow stay as they are. In `actions`, send each step you change with its `id` and only the fields you change; they merge into the live step, and a null field deletes it. */
    content: WorkflowProposalCreateApiContent
    /** The metric numbers behind the proposal, so a human can judge it without re-deriving them. */
    evidence?: WorkflowProposalCreateApiEvidence
    /**
     * Workflow version this was authored against, as read from the workflow. It is the snapshot approve compares against to tell whether someone edited the same steps or fields since, and a defaulted version would read as current however long the producer took.
     * @minimum 1
     */
    base_version: number
    /**
     * The step this is about. Send it for a change to one step: both the evidence and the outcome then read that step's metrics, so a change to one email in a sequence is not measured against the rest. Leave it out only for a change that spans the workflow, such as its exit condition or a step being taken out, which is measured on the workflow's own numbers.
     * @maxLength 200
     * @nullable
     */
    step_id?: string | null
    /**
     * Stable id of the producing agent run or finding. Posting the same one twice returns the existing proposal instead of creating a duplicate.
     * @maxLength 200
     * @nullable
     */
    source_id?: string | null
}

export interface WorkflowProposalApproveRequestApi {
    /** Replace the open staged draft with this proposal's content. Without it, approving while a draft is open returns 409. */
    overwrite?: boolean
    /**
     * The draft_updated_at of the staged draft this overwrite was confirmed against. A draft with a different stamp returns 409 instead of being overwritten. Omit to overwrite unconditionally.
     * @nullable
     */
    expected_draft_updated_at?: string | null
}

export interface WorkflowVersionChangeApi {
    /**
     * Step the field belongs to, or null for a workflow field.
     * @nullable
     */
    step_name: string | null
    /** What changed, as a person reads it, e.g. 'email > subject'. */
    field: string
    /**
     * Value in the version before this one.
     * @nullable
     */
    before: string | null
    /**
     * Value this version published.
     * @nullable
     */
    after: string | null
    /** Whether the suggestion is what changed this field. */
    from_suggestion: boolean
}

export interface WorkflowProposalMetricApi {
    /** What was measured, e.g. 'email open rate'. */
    metric: string
    /**
     * The rate over the window, or null when there was nothing to divide.
     * @nullable
     */
    value: number | null
    /** Observations the rate was computed over. */
    n: number
    /** True when n is too small for the rate to mean anything. Show it labelled, not as a finding. */
    below_minimum_sample: boolean
}

export interface WorkflowProposalVersionOutcomeApi {
    /** Workflow version these numbers belong to. */
    version: number
    /** Whether the suggestion went live as this version. */
    applied?: boolean
    /** Whether the suggestion was written against this version. */
    proposed_against?: boolean
    /** Whether this version still holds what the suggestion changed. */
    carries_change?: boolean
    /** Whether this version also changed something the suggestion did not, which the numbers cannot separate. */
    other_changes?: boolean
    /** What this version changed against the version before it. */
    changes?: WorkflowVersionChangeApi[]
    /**
     * When this version went live.
     * @nullable
     */
    published_at?: string | null
    /** Who published this version. */
    published_by?: UserBasicApi | null
    /** Every version summed into these numbers. The after side runs on while later versions keep the change. */
    versions?: number[]
    /** The metric the suggestion aimed at. */
    target: WorkflowProposalMetricApi
    /** The rate read beside the target, so a lift in one is visible against the other. */
    secondary?: WorkflowProposalMetricApi
    /** Click-through rate over the same window and denominator, since opens alone can move without clicks. */
    click_through: WorkflowProposalMetricApi
    /** Counter-metrics over the same window, so a harmful win is visible. */
    guardrails: WorkflowProposalMetricApi[]
}

export interface WorkflowProposalOutcomeApi {
    /** Every published version around the change, each read over its own time live, so a later edit shows up as its own point rather than ending the comparison. */
    versions: WorkflowProposalVersionOutcomeApi[]
    /** The version the change was proposed against. */
    before: WorkflowProposalVersionOutcomeApi | null
    /** The versions that carried the change. Null until the proposal is applied. */
    after: WorkflowProposalVersionOutcomeApi | null
    /**
     * The version that changed what the suggestion changed, which is where the after side stops. Null while the change is still live.
     * @nullable
     */
    change_ended_at_version: number | null
    /** Counter-metrics that cannot be read yet, named so their absence is not read as zero. */
    unavailable_guardrails: string[]
}

export interface WorkflowProposalRejectRequestApi {
    /**
     * Why this suggestion is wrong for this workflow, in a sentence. Optional. The producer reads it before suggesting again, so a reason stops the same idea coming back in other words.
     * @maxLength 2000
     */
    reason?: string
}

export interface HogFlowPublishRequestApi {
    /** False (default) previews the publish: returns the impact on people in-flight without changing anything. True applies the staged draft to the live workflow. */
    confirm?: boolean
    /** From the preview response — required when confirm=true. Expires after 15 minutes, and any draft edit invalidates it (409), so you always publish the exact draft you previewed. */
    confirm_token?: string
    /**
     * With confirm=true, whether the preview's moves_to_sandbox_sender warning was shown. False refuses the publish (409) when the live workflow changed so that it now moves steps onto the PostHog test sender. Omit it to skip that check.
     * @nullable
     */
    sandbox_sender_warned?: boolean | null
}

export interface HogFlowPublishImpactMoveTargetApi {
    /** Id of the surviving step runs will continue at. */
    action_id: string
    /** Name of the surviving step. */
    name: string
}

export interface HogFlowPublishImpactDeletedStepApi {
    /** Id of the step this publish deletes. */
    action_id: string
    /** Name of the deleted step. */
    name: string
    /**
     * About how many in-flight runs are parked on this step. Null when the count is unavailable.
     * @nullable
     */
    runs: number | null
    /** Where those runs continue (skip-forward). Null when nothing downstream survives. */
    moves_to: HogFlowPublishImpactMoveTargetApi | null
    /** True when runs parked here exit the workflow instead of moving forward. */
    exits: boolean
}

export interface HogFlowPublishImpactEmptyVariableApi {
    /** Variable that renders empty for runs already past its producer. */
    variable: string
    /**
     * Id of the new action that sets it; null when the draft newly declares it as a workflow variable.
     * @nullable
     */
    set_by: string | null
    /** Ids of steps whose content references the variable. */
    referenced_by: string[]
}

export interface HogFlowPublishImpactScheduleConflictApi {
    /** Schedule whose variable overrides reference removed variables. */
    schedule_id: string
    /** Override keys the draft no longer declares as workflow variables. */
    variables: string[]
}

export interface HogFlowPublishImpactApi {
    /** Per deleted step: how many runs are parked there and where they go. Empty for content-only edits. */
    deleted_steps: HogFlowPublishImpactDeletedStepApi[]
    /**
     * In-flight runs whose current step is unknown. Null when the count is unavailable.
     * @nullable
     */
    position_unknown: number | null
    /** Variables that render empty for runs predating their producer. */
    empty_variables: HogFlowPublishImpactEmptyVariableApi[]
    /** Schedules overriding variables the draft removes. */
    schedule_conflicts: HogFlowPublishImpactScheduleConflictApi[]
}

export interface HogFlowPublishResponseApi {
    /** Whether the draft was applied to the live workflow. */
    published: boolean
    /**
     * Runs currently in flight (parked on waits/delays or executing) that will follow the new config once published. Null when the count is unavailable.
     * @nullable
     */
    in_flight_runs: number | null
    /**
     * The staged draft's timestamp, for reference; publishing is confirmed via confirm_token.
     * @nullable
     */
    draft_updated_at: string | null
    /**
     * Echo this back with confirm=true to publish the previewed draft. Only set on previews.
     * @nullable
     */
    confirm_token: string | null
    /** What publishing does to people in-flight. Only set on previews; counts are approximate. */
    impact: HogFlowPublishImpactApi | null
    /**
     * Whether publishing moves email steps of the enabled workflow onto the PostHog test sender, which reaches only verified members of the organization. Only set on previews.
     * @nullable
     */
    moves_to_sandbox_sender: boolean | null
    /** The workflow after publishing (only set when published=true). */
    workflow?: HogFlowApi | null
}

/**
 * * `running` - running
 * * `succeeded` - succeeded
 * * `failed` - failed
 * * `canceled` - canceled
 */
export type HogInvocationRerunFilterStatusEnumApi =
    (typeof HogInvocationRerunFilterStatusEnumApi)[keyof typeof HogInvocationRerunFilterStatusEnumApi]

export const HogInvocationRerunFilterStatusEnumApi = {
    Running: 'running',
    Succeeded: 'succeeded',
    Failed: 'failed',
    Canceled: 'canceled',
} as const

/**
 * Filter shape for the rerun endpoint. `window_start`/`window_end` are required.
 */
export interface HogInvocationRerunFilterApi {
    /** Inclusive lower bound on `scheduled_at` (UTC). */
    window_start: string
    /** Exclusive upper bound on `scheduled_at` (UTC). */
    window_end: string
    /** Restrict to invocations whose latest status is one of these. Defaults to ['failed']. */
    status?: HogInvocationRerunFilterStatusEnumApi[]
    /** Restrict to invocations whose error_kind matches one of these (e.g. 'http_5xx', 'timeout'). */
    error_kind?: string[]
    /**
     * Restrict to invocations whose error_message contains this substring (case-insensitive). Use to isolate one failure mode when error_kind is too coarse (most app-level errors share the 'hog_error' kind).
     * @maxLength 200
     */
    error_message_contains?: string
    /**
     * Skip invocations that have already been attempted this many times or more.
     * @minimum 1
     * @maximum 255
     */
    max_attempts?: number
    /**
     * Maximum number of invocations to rerun in this request. Server-side cap is 10000.
     * @minimum 1
     * @maximum 10000
     */
    max_count?: number
    /**
     * Optional restriction to specific invocation IDs within the window. Capped at 10000 per request. Always combined with `window_start`/`window_end` so the ClickHouse query can be partition-pruned.
     * @maxItems 10000
     */
    invocation_ids?: string[]
}

/**
 * Rerun invocations of a hog function or hog flow from their stored payloads.
 */
export interface HogInvocationRerunRequestApi {
    /** Required. `window_start` / `window_end` pin the query to a small set of date partitions on the `hog_invocation_results` table. Optional `invocation_ids` restricts to specific invocations within that window. */
    filter: HogInvocationRerunFilterApi
}

/**
 * Response from the rerun endpoint. The endpoint only enqueues a wrapper
 * job onto the cyclotron `rerun` queue — the actual ClickHouse paging and
 * re-enqueue work happens asynchronously in the `cdp-rerun-worker` service.
 * Use `rerun_job_id` to look up progress on the wrapper job later.
 */
export interface HogInvocationRerunResponseApi {
    /** ID of the cyclotron wrapper job that will run the rerun. Use this to poll status. */
    rerun_job_id: string
    /** Always 0 — rerun runs asynchronously. Kept for response shape stability. */
    queued_count: number
    /** Always 0 — rerun runs asynchronously. Kept for response shape stability. */
    skipped_count: number
}

/**
 * Whether PostHog paused this one workflow's email sending, and why.
 */
export interface WorkflowEmailPauseStatusApi {
    /** True while this workflow's email is paused because its spam complaint or hard bounce rate crossed a threshold. */
    readonly email_sending_paused: boolean
    /**
     * When the pause started; null when not paused.
     * @nullable
     */
    readonly email_sending_paused_at: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason: string
    /**
     * When sending was last resumed. Detector windows start after this, so resuming does not immediately re-trip on older feedback. Null if never paused.
     * @nullable
     */
    readonly email_sending_resumed_at: string | null
}

export interface HogFlowRevisionBasicApi {
    /** Workflow version this snapshot was published as. */
    readonly version: number
    /** When this version was published. */
    readonly created_at: string
    readonly created_by: UserBasicApi | null
}

export interface PaginatedHogFlowRevisionBasicListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: HogFlowRevisionBasicApi[]
}

export interface HogFlowRevisionApi {
    /** Workflow version this snapshot was published as. */
    readonly version: number
    /** When this version was published. */
    readonly created_at: string
    readonly created_by: UserBasicApi | null
    /** Full snapshot of the workflow's content fields (actions, edges, trigger, etc.) at this version. */
    readonly content: unknown
}

export interface HogFlowRevisionRestoreRequestApi {
    /** Replace the open staged draft with this revision's content. Without it, restoring while a draft is open returns 409. */
    overwrite?: boolean
    /**
     * The draft_updated_at of the staged draft this overwrite was confirmed against. If a draft exists with a different stamp (it was staged or edited since the confirmation was shown), the restore returns 409 instead of overwriting it. Omit to overwrite unconditionally.
     * @nullable
     */
    expected_draft_updated_at?: string | null
}

/**
 * Variable value overrides, merged with the workflow's own variable defaults for this run only.
 */
export type HogFlowRunRequestApiVariables = { [key: string]: unknown }

export interface HogFlowRunRequestApi {
    /** Variable value overrides, merged with the workflow's own variable defaults for this run only. */
    variables?: HogFlowRunRequestApiVariables
}

export interface HogFlowRunResponseApi {
    /** 'queued' once the invocation has been queued for execution. */
    status: string
    /** ID of the queued hog flow invocation. */
    invocation_id: string
}

export interface PatchedHogFlowScheduleApi {
    readonly id?: string
    /** iCalendar RRULE string (e.g. 'FREQ=DAILY;INTERVAL=1'). Must produce occurrences at most once per hour. */
    rrule?: string
    /** ISO 8601 datetime the schedule starts from. */
    starts_at?: string
    /**
     * IANA timezone for interpreting the RRULE (default 'UTC').
     * @maxLength 64
     */
    timezone?: string
    /** Variable value overrides merged with the workflow defaults on each run. */
    variables?: unknown
    /** active, paused, or completed (set once the RRULE's COUNT/UNTIL is exhausted).
     *
     * * `active` - Active
     * * `paused` - Paused
     * * `completed` - Completed */
    readonly status?: HogFlowScheduleStatusEnumApi
    /**
     * Next scheduled fire time, computed by the scheduler.
     * @nullable
     */
    readonly next_run_at?: string | null
    readonly created_at?: string
    readonly updated_at?: string
}

export interface ApplyUtmDefaultsRequestApi {
    /** When true, only count the emails the change would update. Nothing is saved. */
    dry_run?: boolean
    /** Also turn UTM tags on in emails that have them off. Off by default, so those emails keep sending untagged links. */
    enable_where_off?: boolean
}

export interface ApplyUtmDefaultsResponseApi {
    /** Email steps that get (or would get) the team defaults. */
    emails_updated: number
    /** Workflows and broadcasts that contain those email steps. */
    workflows_updated: number
    /** Of those, the ones that are live, so their next send uses the new values. */
    active_workflows_updated: number
    /** Email steps where UTM tags get (or would get) turned on. */
    emails_turned_on: number
    /** Email steps in scope that have UTM tags off. enable_where_off turns them on. */
    emails_off: number
    /** Workflows with emails to update that you can't edit. They keep their old values. */
    workflows_without_access: number
    /** Workflows that could not be saved, for example because they fail validation. They keep their old values. */
    workflows_failed: number
}

export interface BroadcastConversionCandidateApi {
    /** Workflow id. */
    readonly id: string
    /** Workflow name. Empty when unnamed. */
    readonly name: string
    /** Workflow status.
     *
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived */
    readonly status: HogFlowStateEnumApi
}

/**
 * Workflows that only send one email to a batch audience and can move to broadcasts.
 */
export interface BroadcastConversionCandidatesApi {
    /** True when more workflows can move than `results` lists. */
    readonly has_more: boolean
    /** The most recently updated candidates, at most 100. */
    readonly results: readonly BroadcastConversionCandidateApi[]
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

/**
 * Cheap suspension-only read for the persistent scene-wide banner — no reputation computation.
 */
export interface EmailSendingSuspensionStatusApi {
    /** True while workflow email sending is suspended for this project to protect deliverability. */
    readonly email_sending_suspended: boolean
    /**
     * When email sending was suspended; null while sending is enabled.
     * @nullable
     */
    readonly email_sending_suspended_at: string | null
    /** Staff-authored reason shown to customers alongside the suspension notice; empty when not suspended. */
    readonly email_sending_suspension_reason: string
}

export interface WorkflowStatsRowApi {
    /** The workflow these counts are for. */
    workflow_id: string
    /** Successful invocations in the window. */
    succeeded: number
    /** Failed invocations in the window. */
    failed: number
}

/**
 * * `healthy` - healthy
 * * `warning` - warning
 * * `critical` - critical
 * * `suspended` - suspended
 */
export type AwsTenantReputationHealthEnumApi =
    (typeof AwsTenantReputationHealthEnumApi)[keyof typeof AwsTenantReputationHealthEnumApi]

export const AwsTenantReputationHealthEnumApi = {
    Healthy: 'healthy',
    Warning: 'warning',
    Critical: 'critical',
    Suspended: 'suspended',
} as const

/**
 * * `ENABLED` - ENABLED
 * * `REINSTATED` - REINSTATED
 * * `DISABLED` - DISABLED
 */
export type SendingStatusEnumApi = (typeof SendingStatusEnumApi)[keyof typeof SendingStatusEnumApi]

export const SendingStatusEnumApi = {
    Enabled: 'ENABLED',
    Reinstated: 'REINSTATED',
    Disabled: 'DISABLED',
} as const

/**
 * * `DKIM` - DKIM
 * * `DMARC` - DMARC
 * * `SPF` - SPF
 * * `BIMI` - BIMI
 * * `COMPLAINT` - COMPLAINT
 * * `BOUNCE` - BOUNCE
 * * `FEEDBACK_3P` - FEEDBACK_3P
 * * `IP_LISTING` - IP_LISTING
 */
export type FindingTypeEnumApi = (typeof FindingTypeEnumApi)[keyof typeof FindingTypeEnumApi]

export const FindingTypeEnumApi = {
    Dkim: 'DKIM',
    Dmarc: 'DMARC',
    Spf: 'SPF',
    Bimi: 'BIMI',
    Complaint: 'COMPLAINT',
    Bounce: 'BOUNCE',
    Feedback3p: 'FEEDBACK_3P',
    IpListing: 'IP_LISTING',
} as const

/**
 * * `LOW` - LOW
 * * `HIGH` - HIGH
 */
export type ImpactEnumApi = (typeof ImpactEnumApi)[keyof typeof ImpactEnumApi]

export const ImpactEnumApi = {
    Low: 'LOW',
    High: 'HIGH',
} as const

/**
 * An open reputation finding AWS SES raised for this project's email sending.
 */
export interface AwsTenantFindingApi {
    /** What the finding is about: authentication setup (DKIM/DMARC/SPF/BIMI), recipient signals (COMPLAINT/BOUNCE/FEEDBACK_3P), or a blocklist listing (IP_LISTING).
     *
     * * `DKIM` - DKIM
     * * `DMARC` - DMARC
     * * `SPF` - SPF
     * * `BIMI` - BIMI
     * * `COMPLAINT` - COMPLAINT
     * * `BOUNCE` - BOUNCE
     * * `FEEDBACK_3P` - FEEDBACK_3P
     * * `IP_LISTING` - IP_LISTING */
    readonly finding_type: FindingTypeEnumApi
    /** AWS's impact rating. HIGH-impact findings can pause the project's sending automatically.
     *
     * * `LOW` - LOW
     * * `HIGH` - HIGH */
    readonly impact: ImpactEnumApi
    /** AWS's short description of the finding. Often a terse disambiguator (e.g. DKIM1) rather than full remediation prose — finding_type carries the remediation category. */
    readonly description: string
    /**
     * When AWS last updated this finding.
     * @nullable
     */
    readonly last_updated_at: string | null
}

/**
 * Authoritative reputation for this project's SES tenant, as judged and enforced by AWS.
 */
export interface AwsTenantReputationApi {
    /** Overall health derived from AWS's verdicts: healthy (no findings), warning (low-impact findings), critical (high-impact findings — sending may be paused), suspended (the SES tenant's sending is paused). Reflects AWS state only; PostHog-initiated suspensions are reported separately via email_sending_suspended.
     *
     * * `healthy` - healthy
     * * `warning` - warning
     * * `critical` - critical
     * * `suspended` - suspended */
    readonly health: AwsTenantReputationHealthEnumApi
    /** The tenant's aggregate sending status. REINSTATED means sending was re-enabled after a pause and AWS is re-monitoring it.
     *
     * * `ENABLED` - ENABLED
     * * `REINSTATED` - REINSTATED
     * * `DISABLED` - DISABLED */
    readonly sending_status: SendingStatusEnumApi
    /** Open findings, if any, with AWS's remediation guidance. */
    readonly findings: readonly AwsTenantFindingApi[]
}

/**
 * Bounce/complaint rates over the last 30 days of workflow email, computed on the fly from app metrics.
 */
export interface EmailSendingRatesApi {
    /** Hard (permanent) bounces / emails sent over the last 30 days (0-1), matching how AWS counts its bounce rate — transient bounces (greylisting, mailbox full) are excluded. Bounces are counted when the feedback arrives, so the ratio is approximate at the window boundary and capped at 1. */
    readonly bounce_rate: number
    /** Spam complaints / emails sent over the last 30 days (0-1). Complaints are counted when the feedback arrives, so the ratio is approximate at the window boundary and capped at 1. */
    readonly complaint_rate: number
    /** Emails sent in the last 30 days. */
    readonly emails_sent: number
}

/**
 * Bounce/complaint rates over the last 30 days of workflow email, computed on the fly from app metrics.
 */
export interface WorkflowEmailSendingRatesApi {
    /** Hard (permanent) bounces / emails sent over the last 30 days (0-1), matching how AWS counts its bounce rate — transient bounces (greylisting, mailbox full) are excluded. Bounces are counted when the feedback arrives, so the ratio is approximate at the window boundary and capped at 1. */
    readonly bounce_rate: number
    /** Spam complaints / emails sent over the last 30 days (0-1). Complaints are counted when the feedback arrives, so the ratio is approximate at the window boundary and capped at 1. */
    readonly complaint_rate: number
    /** Emails sent in the last 30 days. */
    readonly emails_sent: number
    /** The workflow these rates are for. */
    readonly hog_flow_id: string
    /** Display name of the workflow; empty for unnamed workflows. */
    readonly hog_flow_name: string
    /** True when PostHog paused this workflow's email automatically because its complaint or hard bounce rate crossed a threshold. Independent of the AWS tenant verdict and of the project-wide suspension. */
    readonly email_sending_paused: boolean
    /**
     * When the pause started; null when not paused.
     * @nullable
     */
    readonly email_sending_paused_at: string | null
    /** Plain-language reason for the pause, naming the signal and the window. Empty when not paused. */
    readonly email_sending_paused_reason: string
}

/**
 * How one mailbox provider treated this project's email, from AWS SES's own delivery data.
 */
export interface IspSendingHealthApi {
    /** The recipient mailbox provider, as AWS names it — for example Gmail or Yahoo. */
    readonly isp: string
    /** Emails sent to this provider during the window. */
    readonly emails_sent: number
    /**
     * Emails this provider accepted, divided by emails sent to it (0-1). Acceptance is not inbox placement: a provider can accept a message and still file it as spam. Null when the underlying metric could not be loaded from AWS, which is not the same as zero.
     * @nullable
     */
    readonly delivery_rate: number | null
    /**
     * Hard (permanent) bounces at this provider, divided by emails sent to it (0-1). Null when the underlying metric could not be loaded from AWS.
     * @nullable
     */
    readonly bounce_rate: number | null
    /**
     * Soft (transient) bounces at this provider, divided by emails sent to it (0-1). These are deferrals the provider may accept on a retry, such as a full mailbox, greylisting or rate limiting, so they are counted apart from permanent bounces. Null when the underlying metric could not be loaded from AWS.
     * @nullable
     */
    readonly transient_bounce_rate: number | null
    /**
     * Spam complaints from this provider, divided by the deliveries it reports complaints for (0-1). Null when there is no rate to state — the provider runs no feedback loop, or nothing was delivered — and also when the metric could not be loaded from AWS.
     * @nullable
     */
    readonly complaint_rate: number | null
    /** Deliveries the provider reports complaints for, which is what `complaint_rate` divides by. Far smaller than `emails_sent`, so a caller deciding whether the rate rests on enough volume has to weigh it against this. Zero when there is no base. */
    readonly complaint_base: number
    /** Rates AWS did not return for this provider, from `delivery`, `bounce`, `transient_bounce` and `complaint`. A rate named here is missing, not zero, and the UI says so rather than showing a number. */
    readonly unavailable: readonly string[]
}

/**
 * What the project needs to do for the daily tier check to raise its allowance one step.
 */
export interface EmailSendingNextTierApi {
    /** How many emails the next tier allows per day. */
    readonly emails_per_day: number
    /** Emails the project must send in a day for that day to count toward the next tier. */
    readonly daily_target: number
    /** Separate days the project must reach daily_target on. */
    readonly days_required: number
    /** Days since the last tier change the project reached daily_target on, up to days_required. */
    readonly days_reached: number
    /** The earliest time the next tier can be granted, counted from the last tier change or, before any change, from project creation. */
    readonly not_before: string
}

/**
 * Rates over the short window the daily tier check demotes on, with the limits it applies.
 */
export interface EmailSendingRecentRatesApi {
    /** Days the rates cover. */
    readonly window_days: number
    /** Workflow emails sent in the window. */
    readonly emails_sent: number
    /** Hard bounces divided by emails sent, from 0 to 1. */
    readonly bounce_rate: number
    /** Spam complaints divided by emails sent, from 0 to 1. */
    readonly complaint_rate: number
    /** Spam complaints received in the window, including complaints about emails sent before it. */
    readonly complaints: number
    /** Bounce rate above which the allowance drops. */
    readonly max_bounce_rate: number
    /** Spam complaint rate above which the allowance drops. */
    readonly max_complaint_rate: number
    /** False when the daily check would lower the allowance because of bounces. A window with too few emails to judge counts as within limits. */
    readonly bounces_within_limits: boolean
    /** False when the daily check would lower the allowance because of spam complaints. A window with too few emails and complaints to judge counts as within limits. */
    readonly complaints_within_limits: boolean
}

export interface EmailSendingAllowanceChangeApi {
    /** When the allowance changed. */
    readonly changed_at: string
    /** Emails allowed per day before the change. */
    readonly previous_emails_per_day: number
    /** Emails allowed per day after the change. */
    readonly emails_per_day: number
    /** Why the allowance changed. One of: clean_and_used, trusted_account, inactive, rates_above_threshold, workflow_auto_paused, ses_reputation_high, ses_tenant_paused, staff_suspension, staff_set. */
    readonly reason: string
}

/**
 * How much workflow email this project may send, and how much of that it has used.
 */
export interface EmailSendingAllowanceApi {
    /** The project's current sending tier. Projects start at 0 and move up as they build a clean sending history. */
    readonly tier: number
    /** The highest tier there is, so the current tier can be shown as progress. */
    readonly max_tier: number
    /** How many emails this tier allows per day. */
    readonly emails_per_day: number
    /** The largest audience this tier allows for a single batch send. */
    readonly max_batch_audience: number
    /** Emails sent by this project's workflows in the last 24 hours. */
    readonly emails_sent_last_day: number
    /** True when these allowances are applied to sends. False while they are only being measured. */
    readonly enforced: boolean
    /**
     * The largest audience a single email batch may reach when its sending rate limit is slow enough. Null when no rate limit raises max_batch_audience.
     * @nullable
     */
    readonly rate_limited_max_batch_audience: number | null
    /** How to reach the next tier. Null at the top tier or when PostHog set the tier by hand. */
    readonly next_tier: EmailSendingNextTierApi | null
    /** The rates the daily tier check demotes on. Null when PostHog set the tier by hand. */
    readonly recent_rates: EmailSendingRecentRatesApi | null
    /** Allowance changes from the last 90 days, newest first, at most 5. */
    readonly recent_changes: readonly EmailSendingAllowanceChangeApi[]
}

/**
 * How email from every project in this PostHog region fared, from AWS SES's own delivery data.
 */
export interface EmailInfrastructureHealthApi {
    /** A lower bound on the emails sent during the window, rounded down to one significant figure (1,234,567 sent reads as 1,000,000). The exact count is not exposed. */
    readonly emails_sent_at_least: number
    /** Hard (permanent) bounces divided by emails sent (0-1), rounded up to 0.0001. */
    readonly bounce_rate: number
    /** Spam complaints divided by deliveries to mailbox providers that report complaints (0-1), rounded up to 0.0001. */
    readonly complaint_rate: number
}

export interface TeamEmailReputationResponseApi {
    /** Sending health as judged and enforced by AWS SES for this project's tenant; null when the caller lacks project-wide workflow access, no tenant is provisioned, or AWS is unreachable. */
    readonly aws: AwsTenantReputationApi | null
    /** Project-wide rates across all workflow email in the last 30 days (including sends from since-deleted workflows); null when nothing was sent. */
    readonly reputation: EmailSendingRatesApi | null
    /** Rates per workflow, worst first (complaint rate, then bounce rate), capped at the worst 50. */
    readonly workflows: readonly WorkflowEmailSendingRatesApi[]
    /** Sending health per mailbox provider, busiest first. Empty when the caller lacks project-wide workflow access, no sending domain is verified, or AWS has no data yet. */
    readonly isps: readonly IspSendingHealthApi[]
    /** Sending domains behind the breakdown that another project also sends from, so its counts include that project's email. Empty when every domain is this project's alone. */
    readonly isp_shared_domains: readonly string[]
    /** Sending domains left out of the breakdown because another project sends from them and the caller cannot access that project. Empty when nothing is withheld. */
    readonly isp_withheld_domains: readonly string[]
    /** True while workflow email sending is suspended for this project to protect deliverability. */
    readonly email_sending_suspended: boolean
    /**
     * When email sending was suspended; null while sending is enabled.
     * @nullable
     */
    readonly email_sending_suspended_at: string | null
    /** Staff-authored reason shown to customers alongside the suspension notice; empty when not suspended. */
    readonly email_sending_suspension_reason: string
    /** The project's sending tier, what it allows, and how much of it has been used; null when the caller lacks project-wide workflow access. Tiers grow on their own as the project builds a clean sending record. */
    readonly sending_allowance: EmailSendingAllowanceApi | null
    /** Sending health across every project in this PostHog region over the last 30 whole days, which all send through the same infrastructure. Null when AWS is unreachable or has no data, when the region sent too few emails for its totals to stay private, or while the feature is not yet released to this project. */
    readonly infrastructure: EmailInfrastructureHealthApi | null
}

export type SendCalendarFlowApiAudiencePropertiesItem = { [key: string]: unknown }

export interface SendCalendarBatchJobApi {
    /** ID of the batch run. */
    readonly id: string
    /** Status of the batch run. waiting: the audience's cohort is still calculating. queued and active: the run is enrolling its audience. completed: the whole audience was enrolled. When every enrolled person's run has ended, or a day after the run completed, PostHog checks for errored sends. A completed run stays completed when no send errored, becomes partially_failed when some sends errored, and becomes failed when every send errored. failed also means the run could not enroll its audience. cancelled: someone stopped the run. A send errors when its step throws, for example on a template that does not render. Provider failures such as bounces are not errored sends; read them from the run's metrics.
     *
     * * `waiting` - Waiting
     * * `queued` - Queued
     * * `active` - Active
     * * `completed` - Completed
     * * `partially_failed` - Partially failed
     * * `cancelled` - Cancelled
     * * `failed` - Failed */
    readonly status: HogFlowBatchJobStateEnumApi
    /** When the batch run started. */
    readonly created_at: string
}

export interface SendCalendarFlowApi {
    /** ID of the workflow. */
    readonly id: string
    /**
     * Name of the workflow.
     * @nullable
     */
    readonly name: string | null
    /** The product surface that owns the workflow, such as broadcasts. Null for a plain workflow.
     *
     * * `loops` - Loops
     * * `broadcasts` - Broadcasts
     * * `transactional_emails` - Transactional emails
     * * `transactional_email_keys` - Transactional email keys
     * * `transactional_push` - Transactional push notifications */
    readonly origin_product: HogFlowOriginProductEnumApi | null
    /** User who created the workflow. */
    readonly created_by: UserBasicApi | null
    /**
     * The reader's access level on the workflow.
     * @nullable
     */
    readonly user_access_level: string | null
    /** The trigger type: batch or schedule. */
    readonly trigger_type: string
    /** The property filters of a batch trigger's audience. Empty for a schedule trigger. */
    readonly audience_properties: readonly SendCalendarFlowApiAudiencePropertiesItem[]
    /**
     * persons or accounts for a batch trigger's audience. Null when the trigger does not set it.
     * @nullable
     */
    readonly audience_type: string | null
    /**
     * The 'To' address of the first email step. A schedule trigger has no audience, so it sends here.
     * @nullable
     */
    readonly email_to: string | null
    /**
     * ID of the message category of the first email step.
     * @nullable
     */
    readonly message_category_id: string | null
    /** The schedules that still have sends to come. */
    readonly schedules: readonly HogFlowScheduleApi[]
    /** The batch runs that started inside the requested range. */
    readonly batch_jobs: readonly SendCalendarBatchJobApi[]
}

/**
 * Property filters to apply
 */
export type BlastRadiusRequestApiFilters = { [key: string]: unknown }

/**
 * * `email` - email
 */
export type DedupeKeyEnumApi = (typeof DedupeKeyEnumApi)[keyof typeof DedupeKeyEnumApi]

export const DedupeKeyEnumApi = {
    Email: 'email',
} as const

export interface BlastRadiusRequestApi {
    /** Property filters to apply */
    filters: BlastRadiusRequestApiFilters
    /**
     * Group type index for group-based targeting
     * @nullable
     */
    group_type_index?: number | null
    /** When 'email', count unique email addresses instead of persons, matching how batch email sends deduplicate recipients.
     *
     * * `email` - email */
    dedupe_key?: DedupeKeyEnumApi | null
    /** Whether the workflow contains an email step. The tiered audience limit only applies to email sends; SMS, push, and webhook batches keep the flat limit. Defaults to true. */
    sends_email?: boolean
    /** The workflow's email sending rate limit. A slow enough rate raises the email audience limit. The response's rate_limited field says which rates qualify. */
    email_sending_rate_limit?: HogFlowEmailSendingRateLimitApi | null
    /** Count the audience now instead of reusing a count from the last few minutes. Set it when the count decides whether a send may go ahead. */
    refresh?: boolean
}

/**
 * * `ready` - Ready
 * * `building` - Building
 * * `rebuilding` - Rebuilding
 * * `needs_attention` - Needs attention
 */
export type RealtimeAudienceCohortStateEnumApi =
    (typeof RealtimeAudienceCohortStateEnumApi)[keyof typeof RealtimeAudienceCohortStateEnumApi]

export const RealtimeAudienceCohortStateEnumApi = {
    Ready: 'ready',
    Building: 'building',
    Rebuilding: 'rebuilding',
    NeedsAttention: 'needs_attention',
} as const

export interface RealtimeCohortStatusApi {
    /** The realtime cohort the audience sends to. */
    id: number
    /** The cohort's name. */
    name: string
    /** 'ready' when the cohort's membership is calculated. 'building' or 'rebuilding' while it is still calculating, when a send waits for it. 'needs_attention' when its calculation is stuck.
     *
     * * `ready` - Ready
     * * `building` - Building
     * * `rebuilding` - Rebuilding
     * * `needs_attention` - Needs attention */
    state: RealtimeAudienceCohortStateEnumApi
    /**
     * How far the calculation has come, while the cohort is not ready.
     * @nullable
     */
    percent_complete: number | null
}

export interface RealtimeCohortRefApi {
    /** ID of the realtime cohort. */
    id: number
    /** Name of the realtime cohort. */
    name: string
}

export interface RateLimitedAudienceApi {
    /** The fastest email sending rate limit that raises the audience limit. A faster rate keeps the normal limit. */
    max_emails_per_hour: number
    /** The most days a rate-limited send may take to reach everyone. */
    max_days: number
    /** The audience limit with a rate limit of max_emails_per_hour. A slower rate allows fewer people. */
    limit: number
}

export interface BlastRadiusApi {
    /** Number of users matching the filters */
    affected: number
    /** Total number of users */
    total: number
    /** Maximum allowed audience size for batch triggers for this team. */
    limit: number
    /** The dedupe key that was actually applied to 'affected'. 'email' means it counts unique email addresses; null means it counts persons.
     *
     * * `email` - email */
    dedupe_key: DedupeKeyEnumApi | null
    /** Proof this audience was previewed: pass it to the batch dispatch (confirm_token) after echoing 'affected' to the user. Signs these exact filters; expires in 15 minutes. */
    confirm_token: string
    /** Set when the audience is one realtime cohort. 'affected' is then the cohort's last calculated size, and a batch run waits until the cohort is ready. */
    realtime_cohort?: RealtimeCohortStatusApi | null
    /** Set when a realtime cohort shares the audience with other conditions. Saving that audience fails: a realtime cohort has to be the only condition. */
    realtime_cohort_with_other_conditions?: RealtimeCohortRefApi | null
    /** Set when an email sending rate limit can raise 'limit'. A send at a slow enough rate leaves part of the project's daily email allowance to its other workflows, so it may reach more people over several days. */
    rate_limited?: RateLimitedAudienceApi | null
    /** Keys of the project's test account filters this audience leaves out because they only apply to events, such as event properties. Empty unless the audience filters out test accounts. */
    skipped_test_account_filters?: string[]
}

/**
 * * `generated` - Generated
 * * `custom` - Custom
 */
export type InboundEmailDomainKindEnumApi =
    (typeof InboundEmailDomainKindEnumApi)[keyof typeof InboundEmailDomainKindEnumApi]

export const InboundEmailDomainKindEnumApi = {
    Generated: 'generated',
    Custom: 'custom',
} as const

/**
 * * `pending` - Pending
 * * `active` - Active
 */
export type InboundEmailDomainStatusEnumApi =
    (typeof InboundEmailDomainStatusEnumApi)[keyof typeof InboundEmailDomainStatusEnumApi]

export const InboundEmailDomainStatusEnumApi = {
    Pending: 'pending',
    Active: 'active',
} as const

export interface InboundDomainApi {
    /** The domain's ID. */
    id: string
    /** Mail to any address at this domain reaches this project. */
    domain: string
    /** `generated` is a ready-made address on a PostHog domain. `custom` is the project's own domain.
     *
     * * `generated` - Generated
     * * `custom` - Custom */
    kind: InboundEmailDomainKindEnumApi
    /** `pending` waits for its MX record. Mail is only accepted once `active`.
     *
     * * `pending` - Pending
     * * `active` - Active */
    status: InboundEmailDomainStatusEnumApi
    /**
     * When the MX record was last looked up.
     * @nullable
     */
    mx_checked_at: string | null
    /**
     * When the domain started receiving.
     * @nullable
     */
    activated_at: string | null
    /**
     * When mail to the project last went over the daily limit and was dropped.
     * @nullable
     */
    daily_limit_reached_at: string | null
    /** When the domain was added. */
    created_at: string
}

export interface InboundDomainsOverviewApi {
    /** The project's receiving domains. */
    results: InboundDomainApi[]
    /** Whether this instance offers ready-made addresses. */
    generated_addresses_available: boolean
    /** Domains the project proved it owns, which can receive mail. */
    verified_sending_domains: string[]
    /** The host an MX record has to point at. */
    mx_host: string
    /** The priority to give the MX record. */
    mx_priority: number
    /** The subdomain suggested for receiving. */
    default_subdomain: string
    /** How many days received email is kept. */
    retention_days: number
}

export interface InboundDomainCreateApi {
    /**
     * The domain to receive on, such as `inbound.example.com`.
     * @maxLength 253
     */
    domain: string
    /** Required when the domain has mail hosts or is a whole domain, because receiving moves all its mail to PostHog. */
    confirm_move_mail?: boolean
}

/**
 * * `active` - Active
 * * `missing` - No MX record
 * * `conflict` - Another MX record takes the mail
 * * `taken` - Another project holds the domain
 * * `no_sending_domain` - No verified sending domain covers the domain
 * * `lookup_failed` - DNS did not answer
 */
export type InboundDomainCheckStateEnumApi =
    (typeof InboundDomainCheckStateEnumApi)[keyof typeof InboundDomainCheckStateEnumApi]

export const InboundDomainCheckStateEnumApi = {
    Active: 'active',
    Missing: 'missing',
    Conflict: 'conflict',
    Taken: 'taken',
    NoSendingDomain: 'no_sending_domain',
    LookupFailed: 'lookup_failed',
} as const

export interface InboundDomainCheckApi {
    /** The domain after the check. */
    domain: InboundDomainApi
    /** The result of looking up the MX record.
     *
     * * `active` - Active
     * * `missing` - No MX record
     * * `conflict` - Another MX record takes the mail
     * * `taken` - Another project holds the domain
     * * `no_sending_domain` - No verified sending domain covers the domain
     * * `lookup_failed` - DNS did not answer */
    state: InboundDomainCheckStateEnumApi
    /** The MX records found, as `priority host`. */
    found: string[]
}

export interface InboundDomainPreflightRequestApi {
    /**
     * The domain to check, such as `inbound.example.com`.
     * @maxLength 253
     */
    domain: string
}

export interface InboundDomainPreflightApi {
    /** The domain as it would be stored. */
    domain: string
    /** Whether the project can receive on this domain. */
    eligible: boolean
    /** Why not, in words to show a person. Empty when eligible. */
    reason: string
    /** The verified sending domain that proves ownership. */
    verified_parent: string
    /** True when this is the verified domain itself, not a subdomain. */
    whole_domain: boolean
    /** Mail hosts the domain already points at. Mail would move away from them. */
    existing_mx: string[]
    /** True when an MX record already points at PostHog. */
    points_here: boolean
    /** False when DNS did not answer, so `existing_mx` is unknown. */
    dns_answered: boolean
}

export interface ReceivingAddressRequestApi {
    /** Replace the address. Mail to the old one stops being accepted. */
    rotate?: boolean
}

export interface PushTokenImportCreateApi {
    /** The APNs or Firebase push channel to add the devices to. */
    integration_id: number
    /** A UTF-8 CSV file of up to 20 MB. The first line names the columns: `distinct_id` (the ID your app passes to identify) and `device_token` (the APNs device token or FCM registration token). Other columns are ignored. */
    device_token_file: Blob
    /** Create a person for a distinct ID that has none. Off by default, so devices of unknown people are listed as failed and can be imported later with new persons. */
    create_missing_persons?: boolean
}

/**
 * * `running` - Import running
 * * `completed` - Import completed
 * * `cancelled` - Import cancelled
 * * `failed` - Import failed
 */
export type PushTokenImportStatusEnumApi =
    (typeof PushTokenImportStatusEnumApi)[keyof typeof PushTokenImportStatusEnumApi]

export const PushTokenImportStatusEnumApi = {
    Running: 'running',
    Completed: 'completed',
    Cancelled: 'cancelled',
    Failed: 'failed',
} as const

/**
 * * `invalid_row` - The line is missing a value or a value is too long
 * * `unknown_person` - No person has this distinct ID
 * * `token_mismatch` - The token does not fit this channel
 * * `not_stored` - The device was not stored
 * * `person_processing_disabled` - Person processing is off for this person
 */
export type PushTokenImportRowFailureReasonEnumApi =
    (typeof PushTokenImportRowFailureReasonEnumApi)[keyof typeof PushTokenImportRowFailureReasonEnumApi]

export const PushTokenImportRowFailureReasonEnumApi = {
    InvalidRow: 'invalid_row',
    UnknownPerson: 'unknown_person',
    TokenMismatch: 'token_mismatch',
    NotStored: 'not_stored',
    PersonProcessingDisabled: 'person_processing_disabled',
} as const

export interface PushTokenImportRowFailureApi {
    /** Line of the file, counting the column names as line 1. */
    line: number
    /** The distinct ID on the line. */
    distinct_id: string
    /** The last characters of the line's device token. */
    device_token_suffix: string
    /** Why the device on this line was not imported.
     *
     * * `invalid_row` - The line is missing a value or a value is too long
     * * `unknown_person` - No person has this distinct ID
     * * `token_mismatch` - The token does not fit this channel
     * * `not_stored` - The device was not stored
     * * `person_processing_disabled` - Person processing is off for this person */
    reason: PushTokenImportRowFailureReasonEnumApi
    /** A sentence a person can act on. */
    detail: string
}

export interface PushTokenImportApi {
    /** The import's ID. */
    id: string
    /** The push channel the devices are added to. */
    integration_id: number
    /** `running` while devices are sent. `completed`, `cancelled` and `failed` are final.
     *
     * * `running` - Import running
     * * `completed` - Import completed
     * * `cancelled` - Import cancelled
     * * `failed` - Import failed */
    status: PushTokenImportStatusEnumApi
    /** Whether the import creates missing persons. */
    create_missing_persons: boolean
    /** Devices in the file that the import sends. */
    total_devices: number
    /** Devices sent so far. */
    processed_devices: number
    /** Devices stored on their person. */
    imported_devices: number
    /** Lines that were not imported, for any reason. */
    failed_devices: number
    /** Devices whose distinct ID had no person. */
    unknown_person_devices: number
    /** Repeated lines that were left out. */
    duplicate_lines: number
    /** The first 1,000 lines that were not imported, with the reason for each. */
    failures: PushTokenImportRowFailureApi[]
    /** True when the devices of unknown people can still be imported with new persons. */
    can_import_unknown_persons: boolean
    /** Why a failed import stopped. Empty otherwise. */
    error: string
    /** When the file was uploaded. */
    created_at: string
    /**
     * When the import ended. Empty while it runs, and while a stopped import finishes its last batch.
     * @nullable
     */
    finished_at: string | null
}

export interface PushTokenImportLatestApi {
    /** The newest import into the channel, if any. */
    latest: PushTokenImportApi | null
}

/**
 * * `received` - Received
 * * `filtered` - Filtered
 */
export type ReceivedEmailStatusEnumApi = (typeof ReceivedEmailStatusEnumApi)[keyof typeof ReceivedEmailStatusEnumApi]

export const ReceivedEmailStatusEnumApi = {
    Received: 'received',
    Filtered: 'filtered',
} as const

/**
 * * `spam` - Spam
 * * `auto_reply` - Auto-reply
 * * `rate_limited` - Rate limited
 */
export type ReceivedEmailFilterReasonEnumApi =
    (typeof ReceivedEmailFilterReasonEnumApi)[keyof typeof ReceivedEmailFilterReasonEnumApi]

export const ReceivedEmailFilterReasonEnumApi = {
    Spam: 'spam',
    AutoReply: 'auto_reply',
    RateLimited: 'rate_limited',
} as const

/**
 * * `available` - Available
 * * `too_large` - Too large
 * * `parse_failed` - Parse failed
 * * `not_stored` - Not stored
 */
export type InboundEmailContentStatusEnumApi =
    (typeof InboundEmailContentStatusEnumApi)[keyof typeof InboundEmailContentStatusEnumApi]

export const InboundEmailContentStatusEnumApi = {
    Available: 'available',
    TooLarge: 'too_large',
    ParseFailed: 'parse_failed',
    NotStored: 'not_stored',
} as const

export interface ReceivedEmailPersonApi {
    /** The person's ID. */
    id: string
    /** A distinct ID of the person. */
    distinct_id: string
}

/**
 * * `in_reply_to` - In-Reply-To header
 * * `references` - References header
 */
export type ReceivedEmailMatchMethodEnumApi =
    (typeof ReceivedEmailMatchMethodEnumApi)[keyof typeof ReceivedEmailMatchMethodEnumApi]

export const ReceivedEmailMatchMethodEnumApi = {
    InReplyTo: 'in_reply_to',
    References: 'references',
} as const

export interface ReceivedEmailOriginalSendApi {
    /** The `message_id` the transactional email log knows the send by. */
    message_id: string
    /**
     * The workflow behind the transactional email.
     * @nullable
     */
    workflow_id: string | null
    /** Which header of this email named the send.
     *
     * * `in_reply_to` - In-Reply-To header
     * * `references` - References header */
    match_method: ReceivedEmailMatchMethodEnumApi
}

export const ReceivedEmailApiFilterReason = { ...ReceivedEmailFilterReasonEnumApi, ...BlankEnumApi } as const
export interface ReceivedEmailApi {
    /** The received email's ID. `$email_received_id` on the event holds the same. */
    id: string
    /** The address in the From header. `sender_verified` says if it's real. */
    from_address: string
    /** The display name in the From header. The sender chooses it freely. */
    from_name: string
    /** The subject line. */
    subject: string
    /** The addresses in the To header. */
    to: string[]
    /** The addresses in the Cc header. */
    cc: string[]
    /** The addresses of this project that the mail was delivered to. Use this to route, because a Bcc or a forward doesn't appear in the To header. */
    envelope_recipients: string[]
    /** The Message-ID header. Empty when the sender set none. */
    message_id: string
    /** When the mail arrived. */
    received_at: string
    /** `filtered` email was kept but fired no event.
     *
     * * `received` - Received
     * * `filtered` - Filtered */
    status: ReceivedEmailStatusEnumApi
    /** Why it was filtered. Empty otherwise.
     *
     * * `spam` - Spam
     * * `auto_reply` - Auto-reply
     * * `rate_limited` - Rate limited */
    filter_reason: (typeof ReceivedEmailApiFilterReason)[keyof typeof ReceivedEmailApiFilterReason]
    /** `too_large` keeps no body or raw message. `parse_failed` keeps only the raw message. `not_stored` is filtered mail that keeps only its details.
     *
     * * `available` - Available
     * * `too_large` - Too large
     * * `parse_failed` - Parse failed
     * * `not_stored` - Not stored */
    content_status: InboundEmailContentStatusEnumApi
    /** True when the message has one plainly written From address and the mail server checks prove its domain. When false, the From may be forged. */
    sender_verified: boolean
    /** True when a machine wrote this, such as an out-of-office. */
    auto_submitted: boolean
    /** How many attachments the email has. */
    attachment_count: number
    /** The size of the raw message. */
    size_bytes: number
    /** What the spam scan found: `pass`, `fail`, `gray` or `processing_failed`. Mail that fails keeps only its details, as filtered, and fires no event. */
    spam_verdict: string
    /** The person who sent this. Only set when `sender_verified` is true, so a forged From never matches. */
    person: ReceivedEmailPersonApi | null
    /** The transactional email this answers, matched from headers the sender controls, so it's a hint about the thread and not proof. Null when none was matched. */
    original_send: ReceivedEmailOriginalSendApi | null
}

export interface ReceivedEmailListApi {
    /** Received email, newest first. */
    results: ReceivedEmailApi[]
    /** Whether another page follows. */
    has_more: boolean
    /** Filtered email in the same date range and search. Only counted when `status` is set. */
    filtered_count: number
    /** Whether the project still holds any email, whatever the date range and search. */
    has_any_email: boolean
}

export const ReceivedEmailDetailApiFilterReason = { ...ReceivedEmailFilterReasonEnumApi, ...BlankEnumApi } as const
export interface ReceivedEmailAuthenticationApi {
    /** `pass`, `fail`, `gray` or `processing_failed`. */
    spf: string
    /** `pass`, `fail`, `gray` or `processing_failed`. */
    dkim: string
    /** `pass`, `fail`, `gray` or `processing_failed`. */
    dmarc: string
}

export interface ReceivedEmailVerdictsApi {
    /** `pass`, `fail`, `gray` or `processing_failed`. */
    spam: string
    /** `pass`, `gray` or `processing_failed`. A virus is never kept. Files can only be downloaded after `pass`. */
    virus: string
}

export interface ReceivedEmailHeaderApi {
    /** The header name. */
    name: string
    /** The header value. The sender can write any header, including trace ones. */
    value: string
}

export interface ReceivedEmailAttachmentApi {
    /** The attachment's ID within this email. */
    id: number
    /** The file name the sender gave. Never use it as a path. */
    filename: string
    /** The content type the sender declared. */
    content_type: string
    /** The size in bytes. */
    size: number
    /** The Content-ID that HTML can reference. Empty when there is none. */
    content_id: string
    /** True when the email shows it in the body rather than attaching it. */
    inline: boolean
    /**
     * A short-lived link that downloads the file. Null unless the virus scan passed.
     * @nullable
     */
    download_url: string | null
    /** When `download_url` stops working. */
    expires_at: string
}

export interface ReceivedEmailRawApi {
    /**
     * A short-lived link to the raw MIME message. Null unless it was kept and the virus scan passed.
     * @nullable
     */
    download_url: string | null
    /** When `download_url` stops working. */
    expires_at: string
}

export interface ReceivedEmailDetailApi {
    /** The received email's ID. `$email_received_id` on the event holds the same. */
    id: string
    /** The address in the From header. `sender_verified` says if it's real. */
    from_address: string
    /** The display name in the From header. The sender chooses it freely. */
    from_name: string
    /** The subject line. */
    subject: string
    /** The addresses in the To header. */
    to: string[]
    /** The addresses in the Cc header. */
    cc: string[]
    /** The addresses of this project that the mail was delivered to. Use this to route, because a Bcc or a forward doesn't appear in the To header. */
    envelope_recipients: string[]
    /** The Message-ID header. Empty when the sender set none. */
    message_id: string
    /** When the mail arrived. */
    received_at: string
    /** `filtered` email was kept but fired no event.
     *
     * * `received` - Received
     * * `filtered` - Filtered */
    status: ReceivedEmailStatusEnumApi
    /** Why it was filtered. Empty otherwise.
     *
     * * `spam` - Spam
     * * `auto_reply` - Auto-reply
     * * `rate_limited` - Rate limited */
    filter_reason: (typeof ReceivedEmailDetailApiFilterReason)[keyof typeof ReceivedEmailDetailApiFilterReason]
    /** `too_large` keeps no body or raw message. `parse_failed` keeps only the raw message. `not_stored` is filtered mail that keeps only its details.
     *
     * * `available` - Available
     * * `too_large` - Too large
     * * `parse_failed` - Parse failed
     * * `not_stored` - Not stored */
    content_status: InboundEmailContentStatusEnumApi
    /** True when the message has one plainly written From address and the mail server checks prove its domain. When false, the From may be forged. */
    sender_verified: boolean
    /** True when a machine wrote this, such as an out-of-office. */
    auto_submitted: boolean
    /** How many attachments the email has. */
    attachment_count: number
    /** The size of the raw message. */
    size_bytes: number
    /** What the spam scan found: `pass`, `fail`, `gray` or `processing_failed`. Mail that fails keeps only its details, as filtered, and fires no event. */
    spam_verdict: string
    /** The person who sent this. Only set when `sender_verified` is true, so a forged From never matches. */
    person: ReceivedEmailPersonApi | null
    /** The transactional email this answers, matched from headers the sender controls, so it's a hint about the thread and not proof. Null when none was matched. */
    original_send: ReceivedEmailOriginalSendApi | null
    /** The return path. Empty for a bounce or an auto-reply. */
    envelope_from: string
    /** The addresses in the Reply-To header. */
    reply_to: string[]
    /** The In-Reply-To header. Empty when it's not a reply. */
    in_reply_to: string
    /** What the receiving mail server checked. */
    authentication: ReceivedEmailAuthenticationApi
    /** What the receiving mail server scanned for. */
    verdicts: ReceivedEmailVerdictsApi
    /** The plain text body. */
    text: string
    /** The text with quoted earlier messages removed, on a best-effort basis. The whole text when no quote was found. */
    reply_text: string
    /** The HTML body as sent. Render it only in a sandbox. */
    html: string
    /** True when the body was too long to keep in full. */
    body_truncated: boolean
    /** The message headers, in order. */
    headers: ReceivedEmailHeaderApi[]
    /** The attachments, with short-lived links. */
    attachments: ReceivedEmailAttachmentApi[]
    /** Attachments left out because the email had too many. */
    attachments_dropped: number
    /** The raw message. `raw.eml` for a mail client or a parser. */
    raw: ReceivedEmailRawApi
    /** This email's API path. */
    content_url: string
}

export interface DataSuggestionBuildRequestApi {
    /** The id of a suggestion from the list endpoint. */
    suggestion_id: string
    /** Start a new build when the last one failed. Leave it false when asking for a running build's status. */
    retry?: boolean
    /** Save the built draft in the project and return its workflow_id. Blank settings, like a webhook URL, stay blank and are listed in missing_inputs. Leave it false to get the workflow back without saving. */
    save_draft?: boolean
}

/**
 * * `ready` - Ready
 * * `building` - Building
 * * `failed` - Failed
 */
export type DataSuggestionBuildStatusEnumApi =
    (typeof DataSuggestionBuildStatusEnumApi)[keyof typeof DataSuggestionBuildStatusEnumApi]

export const DataSuggestionBuildStatusEnumApi = {
    Ready: 'ready',
    Building: 'building',
    Failed: 'failed',
} as const

export interface DataSuggestionMissingInputApi {
    /** The id of the workflow step (action) the setting belongs to. */
    step_id: string
    /** The step's name, as the editor shows it. */
    step_name: string
    /** The setting to fill, like 'Webhook URL', 'Email sender' or 'Condition: Is on a paid plan'. */
    field: string
}

export interface DataSuggestionBuildResponseApi {
    /** ready when the draft is built, building while a background build runs (call build again to check), failed when the plan did not produce a valid workflow. A failed result stays until a call sends retry.
     *
     * * `ready` - Ready
     * * `building` - Building
     * * `failed` - Failed */
    status: DataSuggestionBuildStatusEnumApi
    /** With status ready: a validated draft workflow (name, description, trigger, actions, edges, conversion, exit_condition) that the workflow create endpoint accepts from this caller. Saved only with save_draft. Null otherwise. */
    workflow: unknown
    /** Whether an email step reuses a saved email template. */
    uses_saved_template: boolean
    /**
     * With status ready and save_draft: the id of the saved draft workflow. Null otherwise.
     * @nullable
     */
    workflow_id: string | null
    /** With status ready: the settings the draft leaves blank, which must be filled before it is enabled. */
    missing_inputs: DataSuggestionMissingInputApi[]
}

export interface EventWorkflowsBuildRequestApi {
    /**
     * The events to build email workflows for, at most 5. Each event gets at most one draft workflow that starts when the event happens.
     * @minItems 1
     * @maxItems 5
     * @items.maxLength 400
     */
    events: string[]
    /** Start a new build when the last one for these events failed. Leave it false when asking for a running build's status. */
    retry?: boolean
}

export interface EventWorkflowsBuildResponseApi {
    /** ready when at least one draft was saved, building while the background build runs (call again with the same events to check), failed when no event produced a valid workflow. A failed result stays until a call sends retry.
     *
     * * `ready` - Ready
     * * `building` - Building
     * * `failed` - Failed */
    status: DataSuggestionBuildStatusEnumApi
    /** With status ready: the saved draft workflows, which never run until enabled. Empty otherwise. */
    workflow_ids: string[]
}

/**
 * * `signup` - Signup
 * * `onboarding` - Onboarding
 * * `trial` - Trial
 * * `purchase` - Purchase
 * * `churn_risk` - Churn Risk
 * * `failure` - Failure
 * * `support` - Support
 * * `other` - Other
 */
export type DataSuggestionStageEnumApi = (typeof DataSuggestionStageEnumApi)[keyof typeof DataSuggestionStageEnumApi]

export const DataSuggestionStageEnumApi = {
    Signup: 'signup',
    Onboarding: 'onboarding',
    Trial: 'trial',
    Purchase: 'purchase',
    ChurnRisk: 'churn_risk',
    Failure: 'failure',
    Support: 'support',
    Other: 'other',
} as const

/**
 * * `email` - Email
 * * `sms` - Sms
 * * `push` - Push
 * * `slack` - Slack
 * * `webhook` - Webhook
 * * `delay` - Delay
 * * `wait_until` - Wait Until
 * * `branch` - Branch
 * * `split` - Split
 * * `action` - Action
 */
export type DataSuggestionStepKindEnumApi =
    (typeof DataSuggestionStepKindEnumApi)[keyof typeof DataSuggestionStepKindEnumApi]

export const DataSuggestionStepKindEnumApi = {
    Email: 'email',
    Sms: 'sms',
    Push: 'push',
    Slack: 'slack',
    Webhook: 'webhook',
    Delay: 'delay',
    WaitUntil: 'wait_until',
    Branch: 'branch',
    Split: 'split',
    Action: 'action',
} as const

export interface DataSuggestionApi {
    /** Opaque id of this suggestion, valid while the suggestions stay cached. */
    id: string
    /** Suggested workflow name, written by AI from the project's events. */
    name: string
    /** One sentence on what the workflow does. */
    description: string
    /** One sentence on why the workflow fits this project. */
    reason: string
    /** The project event that starts the workflow. */
    trigger_event: string
    /** How often the trigger event fired in the last 7 days. */
    weekly_count: number
    /** The customer lifecycle stage the trigger event marks. Suggestions are ranked by stage first, so welcome and onboarding flows come before busier events.
     *
     * * `signup` - Signup
     * * `onboarding` - Onboarding
     * * `trial` - Trial
     * * `purchase` - Purchase
     * * `churn_risk` - Churn Risk
     * * `failure` - Failure
     * * `support` - Support
     * * `other` - Other */
    stage: DataSuggestionStageEnumApi
    /** The main planned step kinds after the trigger, in order. */
    step_outline: DataSuggestionStepKindEnumApi[]
    /** Whether PostHog prepared this suggestion ahead of time with its workflow already built. Build it with save_draft to save the draft and stop offering the suggestion. */
    premade: boolean
}

export interface DataSuggestionsResponseApi {
    /** ready when suggestions were made (the list can still be empty), generating while a background run makes them (poll current until it ends), ai_not_approved when the organization has not approved AI data processing, unavailable when nothing was made or the run failed.
     *
     * * `ready` - Ready
     * * `generating` - Generating
     * * `ai_not_approved` - Ai Not Approved
     * * `unavailable` - Unavailable */
    status: DataSuggestionsStatusEnumApi
    /** Up to 3 suggested workflows, ranked by lifecycle stage and then by weekly volume. */
    suggestions: DataSuggestionApi[]
    /** Whether the project has a verified email sender. Without one, an email workflow can be saved as a draft but cannot send until a sending domain is added and verified. */
    readonly email_sender_ready: boolean
}

/**
 * * `error_tracking` - Error tracking issue
 * * `early_access` - Early access feature
 * * `survey` - Survey
 * * `feature_flag` - Feature flag
 * * `cohort` - Cohort
 */
export type EmailDraftSourceEnumApi = (typeof EmailDraftSourceEnumApi)[keyof typeof EmailDraftSourceEnumApi]

export const EmailDraftSourceEnumApi = {
    ErrorTracking: 'error_tracking',
    EarlyAccess: 'early_access',
    Survey: 'survey',
    FeatureFlag: 'feature_flag',
    Cohort: 'cohort',
} as const

export interface EmailDraftRequestApi {
    /** The kind of entity the email is about.
     *
     * * `error_tracking` - Error tracking issue
     * * `early_access` - Early access feature
     * * `survey` - Survey
     * * `feature_flag` - Feature flag
     * * `cohort` - Cohort */
    source: EmailDraftSourceEnumApi
    /**
     * ID of that entity: an issue, early access feature or survey UUID, or a feature flag or cohort ID.
     * @maxLength 200
     */
    source_id: string
}

/**
 * * `ai` - AI
 * * `template` - Template
 */
export type EmailDraftOriginEnumApi = (typeof EmailDraftOriginEnumApi)[keyof typeof EmailDraftOriginEnumApi]

export const EmailDraftOriginEnumApi = {
    Ai: 'ai',
    Template: 'template',
} as const

/**
 * * `ai_not_approved` - The organization has not approved AI data processing
 * * `gateway_unconfigured` - The AI gateway is not configured
 * * `rate_limited` - The project used its hourly AI drafts
 * * `timeout` - The model took too long
 * * `model_error` - The model call failed
 * * `invalid_output` - The model returned an unusable draft
 */
export type EmailDraftFallbackReasonEnumApi =
    (typeof EmailDraftFallbackReasonEnumApi)[keyof typeof EmailDraftFallbackReasonEnumApi]

export const EmailDraftFallbackReasonEnumApi = {
    AiNotApproved: 'ai_not_approved',
    GatewayUnconfigured: 'gateway_unconfigured',
    RateLimited: 'rate_limited',
    Timeout: 'timeout',
    ModelError: 'model_error',
    InvalidOutput: 'invalid_output',
} as const

export interface EmailDraftApi {
    /** Email subject line. Empty when there is nothing to draft from. */
    subject: string
    /** Preview text shown after the subject in most inboxes. */
    preheader: string
    /** Email body as HTML paragraphs. */
    html: string
    /** Plain-text version of the body. */
    text: string
    /** Whether a model wrote the draft or it came from the fixed template for this source.
     *
     * * `ai` - AI
     * * `template` - Template */
    generated_by: EmailDraftOriginEnumApi
    /** Why the template was used instead of a model draft. Null for a model draft.
     *
     * * `ai_not_approved` - The organization has not approved AI data processing
     * * `gateway_unconfigured` - The AI gateway is not configured
     * * `rate_limited` - The project used its hourly AI drafts
     * * `timeout` - The model took too long
     * * `model_error` - The model call failed
     * * `invalid_output` - The model returned an unusable draft */
    template_reason: EmailDraftFallbackReasonEnumApi | null
}

export interface WorkflowEmailSandboxProvisionApi {
    /** ID of the project's PostHog test sender. */
    integration_id: number
}

export interface WorkflowEmailSandboxStatusApi {
    /**
     * ID of the project's PostHog test sender, which an email step can use. Null until the sender is set up.
     * @nullable
     */
    integration_id: number | null
    /** The address the PostHog test sender sends from. Blank when the PostHog test sender isn't configured. */
    from_address: string
    /** The sender name emails from the PostHog test sender show, such as 'Acme via PostHog'. */
    display_name: string
    /** Whether PostHog has stopped this organization from using the PostHog test sender. */
    organization_blocked: boolean
    /** Whether the project can add new PostHog test sender steps. Steps it already has keep working either way. */
    adoption_enabled: boolean
}

/**
 * Customer.io snippet name to its content, inlined where a message uses `{{ snippets.name }}`. When PostHog reads the message content with a stored Customer.io App API key, it reads the snippets too.
 */
export type WorkflowImportRequestApiSnippets = { [key: string]: string }

/**
 * Customer.io segment id to the PostHog cohort that replaces it. Segment triggers and segment conditions with no cohort here are left for the team to set.
 */
export type WorkflowImportRequestApiSegmentCohorts = { [key: string]: number }

/**
 * Customer.io layout id to the layout's `body`, from `GET /v1/environments/{environment_id}/layouts/{layout_id}`. An email whose template names a `layout_id` is wrapped in that layout at `{{ content }}`.
 */
export type WorkflowImportRequestApiLayouts = { [key: string]: string }

/**
 * * `customerio` - Customer.io
 */
export type WorkflowImportRequestSourceEnumApi =
    (typeof WorkflowImportRequestSourceEnumApi)[keyof typeof WorkflowImportRequestSourceEnumApi]

export const WorkflowImportRequestSourceEnumApi = {
    Customerio: 'customerio',
} as const

/**
 * The `campaign` object from Customer.io's `GET /v1/environments/{environment_id}/campaigns/{campaign_id}` (Journeys UI API, what the Customer.io CLI and MCP read). Must include `id`, `type`, `edges` and the trigger fields.
 */
export type CustomerioCampaignApiCampaign = { [key: string]: unknown }

export type CustomerioCampaignApiActionsItem = { [key: string]: unknown }

export interface CustomerioCampaignApi {
    /** The `campaign` object from Customer.io's `GET /v1/environments/{environment_id}/campaigns/{campaign_id}` (Journeys UI API, what the Customer.io CLI and MCP read). Must include `id`, `type`, `edges` and the trigger fields. */
    campaign: CustomerioCampaignApiCampaign
    /** The top-level `actions` array from the same response, every step of the automation. */
    actions: CustomerioCampaignApiActionsItem[]
    /** The message templates the actions point at, from `GET /v1/environments/{environment_id}/templates/{template_id}`: a list of template objects, or an object keyed by template id. Leave them out when the project stored a Customer.io App API key: PostHog then reads the content from Customer.io itself. Without either, messages import with empty content. */
    templates?: unknown
}

export interface CustomerioSenderIdentityApi {
    /** The sender identity's id, which templates name in `from_identity_id`. */
    id: string | number
    /** The address the sender sends from. */
    email: string
    /** The sender's display name. */
    name?: string
}

export interface CustomerioSegmentApi {
    /** The segment's id. */
    id: string | number
    /** The segment's name. */
    name: string
    /** The segment's type: `dynamic`, or `static` for a hand-made list. */
    type: string
    /** The segment's rules: the `conditions` object from `GET /v1/environments/{environment_id}/segments/{segment_id}`. Never its members. With rules, a real import turns a dynamic segment the automations check into a real-time cohort when every rule has an exact cohort condition, and uses that cohort. */
    conditions?: unknown
}

export interface WorkflowImportRequestApi {
    /** The tool the automations come from.
     *
     * * `customerio` - Customer.io */
    source: WorkflowImportRequestSourceEnumApi
    /** The automations to import, at most 50. People are never read from these objects. */
    campaigns: CustomerioCampaignApi[]
    /** Customer.io snippet name to its content, inlined where a message uses `{{ snippets.name }}`. When PostHog reads the message content with a stored Customer.io App API key, it reads the snippets too. */
    snippets?: WorkflowImportRequestApiSnippets
    /** Customer.io segment id to the PostHog cohort that replaces it. Segment triggers and segment conditions with no cohort here are left for the team to set. */
    segment_cohorts?: WorkflowImportRequestApiSegmentCohorts
    /** Customer.io layout id to the layout's `body`, from `GET /v1/environments/{environment_id}/layouts/{layout_id}`. An email whose template names a `layout_id` is wrapped in that layout at `{{ content }}`. */
    layouts?: WorkflowImportRequestApiLayouts
    /** Customer.io sender identities, from `GET /v1/environments/{environment_id}/identities?type=email`. Each email gets the PostHog sender with the same address. */
    sender_identities?: CustomerioSenderIdentityApi[]
    /** Customer.io segments, without members: ids, names and types, so the notes can name each segment and flag static ones, and the rules of each segment the automations check, so the import can turn it into a real-time cohort. */
    segments?: CustomerioSegmentApi[]
    /** When true, translate and check the automations but save nothing, to preview the import. */
    dry_run?: boolean
}

/**
 * * `preview` - Preview
 * * `created` - Created
 * * `updated` - Updated
 * * `skipped` - Skipped
 * * `failed` - Failed
 */
export type WorkflowImportStatusEnumApi = (typeof WorkflowImportStatusEnumApi)[keyof typeof WorkflowImportStatusEnumApi]

export const WorkflowImportStatusEnumApi = {
    Preview: 'preview',
    Created: 'created',
    Updated: 'updated',
    Skipped: 'skipped',
    Failed: 'failed',
} as const

/**
 * * `approximated` - Approximated
 * * `unsupported` - Unsupported
 * * `needs_input` - Needs input
 */
export type WorkflowImportNoteLevelEnumApi =
    (typeof WorkflowImportNoteLevelEnumApi)[keyof typeof WorkflowImportNoteLevelEnumApi]

export const WorkflowImportNoteLevelEnumApi = {
    Approximated: 'approximated',
    Unsupported: 'unsupported',
    NeedsInput: 'needs_input',
} as const

export interface WorkflowImportNoteApi {
    /** `approximated`: the step behaves differently in PostHog. `unsupported`: the setting was left out. `needs_input`: the team must set something before enabling.
     *
     * * `approximated` - Approximated
     * * `unsupported` - Unsupported
     * * `needs_input` - Needs input */
    level: WorkflowImportNoteLevelEnumApi
    /** What changed or was left out, and what to do about it. */
    message: string
    /**
     * The workflow step the note is about, or null.
     * @nullable
     */
    step_id: string | null
    /**
     * That step's name, or null.
     * @nullable
     */
    step_name: string | null
}

export interface WorkflowImportResultApi {
    /** The automation's id in Customer.io. */
    source_id: string
    /** The automation's name. */
    name: string
    /** `preview` when dry_run is set, `created` or `updated` for a saved draft, `skipped` when an earlier import of it is no longer a draft, `failed` when the draft does not pass the workflow checks.
     *
     * * `preview` - Preview
     * * `created` - Created
     * * `updated` - Updated
     * * `skipped` - Skipped
     * * `failed` - Failed */
    status: WorkflowImportStatusEnumApi
    /**
     * The draft workflow's id, when one was saved. In a preview, the draft an import would replace.
     * @nullable
     */
    workflow_id: string | null
    /** What the import changed or left out. */
    notes: WorkflowImportNoteApi[]
    /** Why the draft failed the workflow checks, for `failed`. */
    validation_errors: string[]
}

/**
 * * `created` - Created
 * * `reused` - Reused
 * * `would_create` - Would create
 * * `not_converted` - Not converted
 */
export type WorkflowImportSegmentCohortStatusEnumApi =
    (typeof WorkflowImportSegmentCohortStatusEnumApi)[keyof typeof WorkflowImportSegmentCohortStatusEnumApi]

export const WorkflowImportSegmentCohortStatusEnumApi = {
    Created: 'created',
    Reused: 'reused',
    WouldCreate: 'would_create',
    NotConverted: 'not_converted',
} as const

export interface WorkflowImportSegmentCohortApi {
    /** The Customer.io segment's id. */
    segment_id: string
    /** The segment's name. */
    segment_name: string
    /** `created`: the import made a real-time cohort from the segment's rules. `reused`: an earlier import made it. `would_create`: a real import makes one, in a preview. `not_converted`: no cohort is used, see `reason`.
     *
     * * `created` - Created
     * * `reused` - Reused
     * * `would_create` - Would create
     * * `not_converted` - Not converted */
    status: WorkflowImportSegmentCohortStatusEnumApi
    /**
     * The cohort's id, when there is one.
     * @nullable
     */
    cohort_id: number | null
    /**
     * Why the segment was not turned into a cohort.
     * @nullable
     */
    reason: string | null
}

export interface WorkflowImportResponseApi {
    /** One result per automation, in request order. */
    results: WorkflowImportResultApi[]
    /** True when PostHog read message content from Customer.io with the project's stored App API key. */
    content_fetched: boolean
    /** One entry per dynamic segment the automations check that was passed with its rules and had no cohort in segment_cohorts. */
    segment_cohorts: WorkflowImportSegmentCohortApi[]
}

export interface WorkflowImportRecordApi {
    /** The import record's id. */
    readonly id: string
    /** The tool the workflow was imported from. */
    readonly source: string
    /** The automation's id in that tool. */
    readonly source_id: string
    /** The automation's name in that tool. */
    readonly source_name: string
    /**
     * The workflow.
     * @nullable
     */
    readonly hog_flow: string | null
    /** What the import changed or left out. */
    readonly notes: readonly WorkflowImportNoteApi[]
    /** When the workflow was last imported. */
    readonly updated_at: string
}

export type PeopleImportCreateApiRowsItem = { [key: string]: string }

export interface PeopleImportCreateApi {
    /**
     * Name of the static cohort that holds the imported people.
     * @maxLength 400
     */
    name: string
    /**
     * One object per person. Each needs "email". An optional "distinct_id" picks the person to update or create, and an "id" column counts as the distinct_id when there is no "distinct_id" column. Without either, the row updates the person with that email, or creates one keyed by the email. Every other key is set as a person property.
     * @maxItems 50000
     */
    rows: PeopleImportCreateApiRowsItem[]
}

export interface PeopleImportApi {
    /** The static cohort that fills with the imported people. */
    cohort_id: number
    /** People created or updated. */
    row_count: number
    /** Rows that create a person who isn't in PostHog yet. */
    new_people: number
    /** Person properties the rows set. */
    columns: string[]
    /** Rows dropped for a missing or invalid email. */
    dropped_invalid_email: number
    /** Rows dropped because an earlier row had the email or distinct ID. */
    dropped_duplicate_email: number
    /** Rows dropped for holding more than 4KB of data. */
    dropped_too_large: number
}

/**
 * * `off` - Off
 * * `opt_out` - Opt Out
 * * `opt_in` - Opt In
 */
export type EmailTrackingConsentModeEnumApi =
    (typeof EmailTrackingConsentModeEnumApi)[keyof typeof EmailTrackingConsentModeEnumApi]

export const EmailTrackingConsentModeEnumApi = {
    Off: 'off',
    OptOut: 'opt_out',
    OptIn: 'opt_in',
} as const

export interface WorkflowSendingRulesApi {
    /** The project these sending rules belong to. */
    readonly project_id: number
    /** Optional. The project_id from the rules being changed. The update is rejected when it does not match the current project, so a change never lands in a project the user did not look at. */
    expected_project_id?: number
    /**
     * The most marketing messages one person gets in the window, across all workflows and broadcasts. Set it together with marketing_frequency_cap_window_days, or set both to null to turn the cap off. Transactional messages are never capped. The recommended cap is 1 message every 2 days.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    marketing_frequency_cap_max_messages?: number | null
    /**
     * The length of the rolling frequency cap window, in days. Set it together with marketing_frequency_cap_max_messages, or set both to null to turn the cap off.
     * @minimum 1
     * @maximum 30
     * @nullable
     */
    marketing_frequency_cap_window_days?: number | null
    /**
     * How many hours a marketing message over the frequency cap waits for a free slot before it is skipped. Null skips it right away. A held message sends as soon as one of the person's earlier messages leaves the window.
     * @minimum 1
     * @maximum 168
     * @nullable
     */
    marketing_frequency_cap_hold_hours?: number | null
    /** Whether tracking opens and clicks on marketing email needs the recipient's consent. 'off' follows each email step's own setting, 'opt_out' tracks unless the recipient objected, and 'opt_in' tracks only recipients who consented. Transactional email is never affected.
     *
     * * `off` - Off
     * * `opt_out` - Opt Out
     * * `opt_in` - Opt In */
    email_tracking_consent_mode?: EmailTrackingConsentModeEnumApi
    /** Capture email sends, opens, clicks and bounces as PostHog events, so they can be used in insights and funnels. These events count toward the project's event usage. */
    capture_workflows_engagement_events?: boolean
}

export interface PatchedWorkflowSendingRulesApi {
    /** The project these sending rules belong to. */
    readonly project_id?: number
    /** Optional. The project_id from the rules being changed. The update is rejected when it does not match the current project, so a change never lands in a project the user did not look at. */
    expected_project_id?: number
    /**
     * The most marketing messages one person gets in the window, across all workflows and broadcasts. Set it together with marketing_frequency_cap_window_days, or set both to null to turn the cap off. Transactional messages are never capped. The recommended cap is 1 message every 2 days.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    marketing_frequency_cap_max_messages?: number | null
    /**
     * The length of the rolling frequency cap window, in days. Set it together with marketing_frequency_cap_max_messages, or set both to null to turn the cap off.
     * @minimum 1
     * @maximum 30
     * @nullable
     */
    marketing_frequency_cap_window_days?: number | null
    /**
     * How many hours a marketing message over the frequency cap waits for a free slot before it is skipped. Null skips it right away. A held message sends as soon as one of the person's earlier messages leaves the window.
     * @minimum 1
     * @maximum 168
     * @nullable
     */
    marketing_frequency_cap_hold_hours?: number | null
    /** Whether tracking opens and clicks on marketing email needs the recipient's consent. 'off' follows each email step's own setting, 'opt_out' tracks unless the recipient objected, and 'opt_in' tracks only recipients who consented. Transactional email is never affected.
     *
     * * `off` - Off
     * * `opt_out` - Opt Out
     * * `opt_in` - Opt In */
    email_tracking_consent_mode?: EmailTrackingConsentModeEnumApi
    /** Capture email sends, opens, clicks and bounces as PostHog events, so they can be used in insights and funnels. These events count toward the project's event usage. */
    capture_workflows_engagement_events?: boolean
}

/**
 * * `channel` - Channel
 * * `domain` - Domain
 * * `opt-outs` - Opt-outs
 * * `sending-rules` - Sending rules
 * * `email-template` - Email template
 * * `first-workflow` - First workflow
 */
export type SetupStepKeyEnumApi = (typeof SetupStepKeyEnumApi)[keyof typeof SetupStepKeyEnumApi]

export const SetupStepKeyEnumApi = {
    Channel: 'channel',
    Domain: 'domain',
    OptOuts: 'opt-outs',
    SendingRules: 'sending-rules',
    EmailTemplate: 'email-template',
    FirstWorkflow: 'first-workflow',
} as const

export interface WorkflowSetupStepApi {
    /** Which setup step this is. The steps come in the order the setup wizard asks for them.
     *
     * * `channel` - Channel
     * * `domain` - Domain
     * * `opt-outs` - Opt-outs
     * * `sending-rules` - Sending rules
     * * `email-template` - Email template
     * * `first-workflow` - First workflow */
    key: SetupStepKeyEnumApi
    /** Whether the project has done this step. */
    done: boolean
    /** The step's name, as the app shows it. */
    title: string
    /** What the person does to finish the step. */
    next_step: string
    /** Link to the place in the app where the person does this step. */
    app_url: string
}

export interface WorkflowSetupStatusApi {
    /** Every messaging setup step, in order. */
    steps: WorkflowSetupStepApi[]
    /** Whether an email workflow can send. Needs a connected email channel on a verified domain, and email sending must not be paused for the project. SMS and push use their own channels, and automations that only post to tools like Slack or call webhooks need none of these steps. */
    ready_to_send_email: boolean
    /** Whether email sending is paused for the project, so no email sends even with a verified domain. The person contacts PostHog support to resume it. */
    email_sending_paused: boolean
    /** The first step that is not done, or null when every step is done.
     *
     * * `channel` - Channel
     * * `domain` - Domain
     * * `opt-outs` - Opt-outs
     * * `sending-rules` - Sending rules
     * * `email-template` - Email template
     * * `first-workflow` - First workflow */
    next_open_step: SetupStepKeyEnumApi | null
}

export type HogFlowTemplatesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type HogFlowTemplatesLogsRetrieveParams = {
    /**
     * Only return entries after this ISO 8601 timestamp. Defaults to 7 days ago; pass an explicit value to read further back.
     */
    after?: string
    /**
     * Only return entries before this ISO 8601 timestamp.
     */
    before?: string
    /**
     * Filter logs to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Comma-separated log levels to include, e.g. 'WARN,ERROR'. Valid levels: DEBUG, LOG, INFO, WARN, ERROR.
     * @minLength 1
     */
    level?: string
    /**
     * Maximum number of log entries to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of log entries to skip before the first returned entry (default 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Case-insensitive substring search across log messages.
     * @minLength 1
     */
    search?: string
}

export type HogFlowsListParams = {
    /**
     * Pass `true` to return broadcasts plus the ordinary workflows the broadcasts UI can render: a batch trigger and a single email step.
     */
    broadcast_eligible?: boolean
    /**
     * Comma-separated broadcast statuses as the broadcasts UI shows them: draft, scheduled, sending, sent, partially_sent, failed, archived. Scheduled, sending, sent, partially_sent and failed come from the latest run and whether a schedule still has sends to come. A latest run that is completed reads as sent, partially_failed as partially_sent, and failed or cancelled as failed. With a schedule still to come, a completed or partially_failed latest run reads as scheduled.
     */
    broadcast_status?: string
    created_at?: string
    /**
     * Filter to workflows created by the user with this uuid.
     */
    created_by?: string
    id?: string
    /**
     * Pass `true` to order by when each workflow's newest completed or partially_failed run finished, newest first. Workflows that never finished such a run come last.
     */
    latest_send_first?: boolean
    /**
     * Number of results to return per page.
     * @maximum 500
     */
    limit?: number
    /**
     * Only workflows whose name contains this text, ignoring case. Unlike `search`, it never reads descriptions, tags or step content.
     */
    name?: string
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only workflows someone turned suggestions on for.
     */
    optimization_enabled?: boolean
    /**
     * Filter to workflows owned by a product surface, e.g. `loops` for Desktop loops.
     */
    origin_product?: HogFlowsListOriginProduct
    /**
     * Case-insensitive search. Matches workflow name, description and tag names first; only when nothing matches those, it matches step names and the subject line, preheader and body text of email steps, in both the live workflow and its pending draft.
     */
    search?: string
    /**
     * Filter to workflows started from this record, as '<kind>:<id>', e.g. `early_access:<id>`.
     */
    source_record?: string
    /**
     * * `draft` - Draft
     * * `active` - Active
     * * `archived` - Archived
     */
    status?: HogFlowsListStatus
    /**
     * JSON-encoded list of tag names, e.g. ["growth", "onboarding"]. Returns workflows that carry at least one of these tags.
     */
    tags?: string
    /**
     * Filter by trigger config as a JSON object. Returns workflows whose trigger contains the given object, e.g. {"type": "event"}.
     */
    trigger?: string
    /**
     * Comma-separated workflow types. `loop` and `broadcast` return the workflows those surfaces own; `messaging` returns the remaining workflows with an email, SMS, or push action, and `automation` the rest.
     */
    type?: string
    updated_at?: string
}

export type HogFlowsListOriginProduct = (typeof HogFlowsListOriginProduct)[keyof typeof HogFlowsListOriginProduct]

export const HogFlowsListOriginProduct = {
    Broadcasts: 'broadcasts',
    Loops: 'loops',
    TransactionalEmails: 'transactional_emails',
    TransactionalPush: 'transactional_push',
} as const

export type HogFlowsListStatus = (typeof HogFlowsListStatus)[keyof typeof HogFlowsListStatus]

export const HogFlowsListStatus = {
    Active: 'active',
    Archived: 'archived',
    Draft: 'draft',
} as const

export type HogFlowsAssetsRetrieveParams = {
    /**
     * Only return assets sent by this email step (action node id) — used to drill in from a step's metric.
     * @minLength 1
     */
    action_id?: string
    /**
     * Start of the time range, matched on sent time. Relative ('-30d', '-24h') or ISO 8601. Defaults to -30d (the retention window) — bounds the ClickHouse partition scan.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range, matched on sent time. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Only return assets sent to this distinct_id.
     * @minLength 1
     */
    distinct_id?: string
    /**
     * Only return the asset for this specific workflow run — used to deep-link from a single log entry to the email it sent. Returns 0 rows when the send had no captured asset (text-only, kill-switch off, or standalone email).
     * @minLength 1
     */
    invocation_id?: string
    /**
     * Maximum number of assets to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of assets to skip, for pagination.
     * @minimum 0
     */
    offset?: number
    /**
     * Only return assets for this batch run (HogFlowBatchJob id). Pass an empty string to return only event-triggered (non-batch) assets; omit to return all.
     */
    parent_run_id?: string
    /**
     * Case-insensitive substring match on recipient email or subject.
     * @minLength 1
     */
    search?: string
}

export type HogFlowsAssetContentRetrieveParams = {
    /**
     * The email step (action node) that sent the email. Defaults to empty for standalone email sends.
     */
    action_id?: string
    /**
     * The workflow run the email was sent in.
     * @minLength 1
     */
    invocation_id: string
}

export type HogFlowsInvocationResultsRetrieveParams = {
    /**
     * Start of the time range, matched on scheduled time. Relative ('-7d', '-24h') or ISO 8601. Defaults to -7d — bounds the ClickHouse partition scan, so widen it explicitly for older runs.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range, matched on scheduled time. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Only return invocations triggered for this distinct_id (the person the run executed for).
     * @minLength 1
     */
    distinct_id?: string
    /**
     * Only return invocations whose latest error_message contains this substring (case-insensitive). Matches the rerun endpoint's filter of the same name, so callers can check what a rerun would target.
     * @minLength 1
     * @maxLength 200
     */
    error_message_contains?: string
    /**
     * Maximum number of invocations to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Comma-separated invocation statuses to include, e.g. 'failed' or 'success,failed'.
     * @minLength 1
     */
    status?: string
}

export type HogFlowsInvocationResultsCountRetrieveParams = {
    /**
     * Start of the time range, matched on scheduled time. Relative ('-7d', '-24h') or ISO 8601. Defaults to -7d — bounds the ClickHouse partition scan, so widen it explicitly for older runs.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range, matched on scheduled time. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Only return invocations triggered for this distinct_id (the person the run executed for).
     * @minLength 1
     */
    distinct_id?: string
    /**
     * Only return invocations whose latest error_message contains this substring (case-insensitive). Matches the rerun endpoint's filter of the same name, so callers can check what a rerun would target.
     * @minLength 1
     * @maxLength 200
     */
    error_message_contains?: string
    /**
     * Comma-separated invocation statuses to include, e.g. 'failed' or 'success,failed'.
     * @minLength 1
     */
    status?: string
}

export type HogFlowsLogsRetrieveParams = {
    /**
     * Only return entries after this ISO 8601 timestamp. Defaults to 7 days ago; pass an explicit value to read further back.
     */
    after?: string
    /**
     * Only return entries before this ISO 8601 timestamp.
     */
    before?: string
    /**
     * Filter logs to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Comma-separated log levels to include, e.g. 'WARN,ERROR'. Valid levels: DEBUG, LOG, INFO, WARN, ERROR.
     * @minLength 1
     */
    level?: string
    /**
     * Maximum number of log entries to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of log entries to skip before the first returned entry (default 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Case-insensitive substring search across log messages.
     * @minLength 1
     */
    search?: string
}

export type HogFlowsMetricsRetrieveParams = {
    /**
     * Start of the time range. Accepts relative formats like '-7d', '-24h' or ISO 8601 timestamps. Defaults to '-7d'.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Group the series by metric 'name' or 'kind'. Defaults to 'kind'.
     *
     * * `name` - name
     * * `kind` - kind
     * @minLength 1
     */
    breakdown_by?: HogFlowsMetricsRetrieveBreakdownBy
    /**
     * Filter metrics to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Time bucket size for the series. One of: hour, day, week. Defaults to 'day'.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * @minLength 1
     */
    interval?: HogFlowsMetricsRetrieveInterval
    /**
     * Comma-separated metric kinds to filter by, up to 50, e.g. 'success,failure'. With breakdown_by=kind, each named kind is returned, as zeros when it has no rows.
     * @minLength 1
     */
    kind?: string
    /**
     * Comma-separated metric names to filter by, up to 50. With breakdown_by=name, each named metric is returned, as zeros when it has no rows.
     * @minLength 1
     */
    name?: string
}

export type HogFlowsMetricsRetrieveBreakdownBy =
    (typeof HogFlowsMetricsRetrieveBreakdownBy)[keyof typeof HogFlowsMetricsRetrieveBreakdownBy]

export const HogFlowsMetricsRetrieveBreakdownBy = {
    Name: 'name',
    Kind: 'kind',
} as const

export type HogFlowsMetricsRetrieveInterval =
    (typeof HogFlowsMetricsRetrieveInterval)[keyof typeof HogFlowsMetricsRetrieveInterval]

export const HogFlowsMetricsRetrieveInterval = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
} as const

export type HogFlowsMetricsTotalsRetrieveParams = {
    /**
     * Start of the time range. Accepts relative formats like '-7d', '-24h' or ISO 8601 timestamps. Defaults to '-7d'.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Group the series by metric 'name' or 'kind'. Defaults to 'kind'.
     *
     * * `name` - name
     * * `kind` - kind
     * @minLength 1
     */
    breakdown_by?: HogFlowsMetricsTotalsRetrieveBreakdownBy
    /**
     * Filter metrics to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Time bucket size for the series. One of: hour, day, week. Defaults to 'day'.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * @minLength 1
     */
    interval?: HogFlowsMetricsTotalsRetrieveInterval
    /**
     * Comma-separated metric kinds to filter by, up to 50, e.g. 'success,failure'. With breakdown_by=kind, each named kind is returned, as zeros when it has no rows.
     * @minLength 1
     */
    kind?: string
    /**
     * Comma-separated metric names to filter by, up to 50. With breakdown_by=name, each named metric is returned, as zeros when it has no rows.
     * @minLength 1
     */
    name?: string
}

export type HogFlowsMetricsTotalsRetrieveBreakdownBy =
    (typeof HogFlowsMetricsTotalsRetrieveBreakdownBy)[keyof typeof HogFlowsMetricsTotalsRetrieveBreakdownBy]

export const HogFlowsMetricsTotalsRetrieveBreakdownBy = {
    Name: 'name',
    Kind: 'kind',
} as const

export type HogFlowsMetricsTotalsRetrieveInterval =
    (typeof HogFlowsMetricsTotalsRetrieveInterval)[keyof typeof HogFlowsMetricsTotalsRetrieveInterval]

export const HogFlowsMetricsTotalsRetrieveInterval = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
} as const

export type HogFlowsMetricsVersionRetrieveParams = {
    /**
     * Start of the time range. Accepts relative formats like '-7d', '-24h' or ISO 8601 timestamps. Defaults to '-7d'.
     * @minLength 1
     */
    after?: string
    /**
     * End of the time range. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
    /**
     * Group the series by metric 'name' or 'kind'. Defaults to 'kind'.
     *
     * * `name` - name
     * * `kind` - kind
     * @minLength 1
     */
    breakdown_by?: HogFlowsMetricsVersionRetrieveBreakdownBy
    /**
     * Filter metrics to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Time bucket size for the series. One of: hour, day, week. Defaults to 'day'.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * @minLength 1
     */
    interval?: HogFlowsMetricsVersionRetrieveInterval
    /**
     * Comma-separated metric kinds to filter by, up to 50, e.g. 'success,failure'. With breakdown_by=kind, each named kind is returned, as zeros when it has no rows.
     * @minLength 1
     */
    kind?: string
    /**
     * Comma-separated metric names to filter by, up to 50. With breakdown_by=name, each named metric is returned, as zeros when it has no rows.
     * @minLength 1
     */
    name?: string
    /**
     * Read one workflow version's series: every run of that version, keyed on the workflow. The unversioned read keys batch and broadcast runs on the run instead, so it is not the sum of the versions; compare versions with each other, not with it.
     */
    version: number
}

export type HogFlowsMetricsVersionRetrieveBreakdownBy =
    (typeof HogFlowsMetricsVersionRetrieveBreakdownBy)[keyof typeof HogFlowsMetricsVersionRetrieveBreakdownBy]

export const HogFlowsMetricsVersionRetrieveBreakdownBy = {
    Name: 'name',
    Kind: 'kind',
} as const

export type HogFlowsMetricsVersionRetrieveInterval =
    (typeof HogFlowsMetricsVersionRetrieveInterval)[keyof typeof HogFlowsMetricsVersionRetrieveInterval]

export const HogFlowsMetricsVersionRetrieveInterval = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
} as const

export type HogFlowsProposalsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 500
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only return proposals in this status (suggested, approved, rejected, applied).
     */
    status?: HogFlowsProposalsListStatus
}

export type HogFlowsProposalsListStatus = (typeof HogFlowsProposalsListStatus)[keyof typeof HogFlowsProposalsListStatus]

export const HogFlowsProposalsListStatus = {
    Applied: 'applied',
    Approved: 'approved',
    Rejected: 'rejected',
    Suggested: 'suggested',
} as const

export type HogFlowsRevisionsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 500
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type HogFlowsMetricsGlobalRetrieveParams = {
    /**
     * Start of the window, matched on metric time. Relative ('-7d', '-24h') or ISO 8601. Defaults to -7d.
     * @minLength 1
     */
    after?: string
    /**
     * End of the window. Same format as 'after'. Defaults to now.
     * @minLength 1
     */
    before?: string
}

export type HogFlowsReputationRetrieveParams = {
    /**
     * Case-insensitive workflow name filter. Applied before the worst-50 cap, so it finds workflows the unfiltered response cuts off.
     */
    search?: string
}

export type HogFlowsSendCalendarRetrieveParams = {
    /**
     * End of the shown range, exclusive, as an ISO 8601 datetime. At most 92 days after start.
     */
    end: string
    /**
     * Comma-separated workflow IDs, at most 200. Only these workflows are returned.
     * @minLength 1
     */
    ids?: string
    /**
     * Start of the shown range, inclusive, as an ISO 8601 datetime.
     */
    start: string
}

export type PushTokenImportsLatestRetrieveParams = {
    /**
     * The push channel whose newest import to return.
     */
    integration_id: number
}

export type ReceivedEmailsListParams = {
    /**
     * Only email received at or after this time. Defaults to 7 days ago. Received email is kept for 30 days.
     */
    date_from?: string
    /**
     * Only email received before this time.
     */
    date_to?: string
    /**
     * Page size.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Emails to skip.
     * @minimum 0
     */
    offset?: number
    /**
     * Part of the sender, subject or recipient, or an exact `message_id`.
     */
    search?: string
    /**
     * `received` fired an event. `filtered` was kept but fired none, such as spam and auto-replies. Leave out for both.
     *
     * * `received` - Received
     * * `filtered` - Filtered
     * @minLength 1
     */
    status?: ReceivedEmailsListStatus
}

export type ReceivedEmailsListStatus = (typeof ReceivedEmailsListStatus)[keyof typeof ReceivedEmailsListStatus]

export const ReceivedEmailsListStatus = {
    Received: 'received',
    Filtered: 'filtered',
} as const

export type WorkflowImportsForWorkflowRetrieveParams = {
    /**
     * The workflow to read the import of.
     */
    hog_flow_id: string
}
