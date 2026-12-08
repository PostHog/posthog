/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface HogsTopicApi {
    readonly id: string
    /** @maxLength 255 */
    title: string
    mission: string
    /** @nullable */
    readonly conversation_id: string | null
    readonly created_at: string
}

export interface PaginatedHogsTopicListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: HogsTopicApi[]
}

export interface HogGoalInsightApi {
    /** Short ID of the saved insight. */
    short_id: string
    /** Name of the saved insight. */
    name: string
}

/**
 * * `primary` - Primary
 * * `secondary` - Secondary
 */
export type HogGoalRoleEnumApi = (typeof HogGoalRoleEnumApi)[keyof typeof HogGoalRoleEnumApi]

export const HogGoalRoleEnumApi = {
    Primary: 'primary',
    Secondary: 'secondary',
} as const

/**
 * * `up` - Higher is better
 * * `down` - Lower is better
 */
export type HogGoalDirectionEnumApi = (typeof HogGoalDirectionEnumApi)[keyof typeof HogGoalDirectionEnumApi]

export const HogGoalDirectionEnumApi = {
    Up: 'up',
    Down: 'down',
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
 * * `derived` - Derived
 * * `person` - Person
 */
export type HogGoalRhythmSourceEnumApi = (typeof HogGoalRhythmSourceEnumApi)[keyof typeof HogGoalRhythmSourceEnumApi]

export const HogGoalRhythmSourceEnumApi = {
    Derived: 'derived',
    Person: 'person',
} as const

export interface HogGoalRhythmApi {
    /** Calendar period compared by the check.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period: CalendarUnitEnumApi
    /** How the cadence was chosen.
     *
     * * `derived` - Derived
     * * `person` - Person */
    source: HogGoalRhythmSourceEnumApi
}

export interface HogGoalSampleApi {
    /** First project-local date in the window, inclusive. */
    start: string
    /** End of the window, exclusive. */
    end: string
    /**
     * Exact measured value for the window.
     * @nullable
     */
    value: number | null
    /**
     * Funnel entrants, when applicable.
     * @nullable
     */
    entrants: number | null
    /**
     * Funnel entrants who converted, when applicable.
     * @nullable
     */
    converted: number | null
}

export interface HogGoalBaselineApi {
    /** First project-local date in the window, inclusive. */
    start: string
    /** End of the window, exclusive. */
    end: string
    /** Median value of the calibration periods. */
    center: number
    /** Half-width of the normal range around the median. */
    band: number
    /** Number of complete calibration periods. */
    periods: number
    /** Observed calibration period nearest the median. */
    representative: HogGoalSampleApi
}

/**
 * * `better` - Better
 * * `worse` - Worse
 * * `flat` - Flat
 * * `learning` - Learning
 * * `unknown` - Unknown
 */
export type HogGoalTrendDirectionEnumApi =
    (typeof HogGoalTrendDirectionEnumApi)[keyof typeof HogGoalTrendDirectionEnumApi]

export const HogGoalTrendDirectionEnumApi = {
    Better: 'better',
    Worse: 'worse',
    Flat: 'flat',
    Learning: 'learning',
    Unknown: 'unknown',
} as const

/**
 * * `count` - Count
 * * `percent` - Percent
 */
export type HogGoalTrendUnitEnumApi = (typeof HogGoalTrendUnitEnumApi)[keyof typeof HogGoalTrendUnitEnumApi]

export const HogGoalTrendUnitEnumApi = {
    Count: 'count',
    Percent: 'percent',
} as const

export interface HogGoalWindowApi {
    /** First project-local date in the window, inclusive. */
    start: string
    /** End of the window, exclusive. */
    end: string
}

export interface HogGoalTrendApi {
    /** Latest result against the normal range.
     *
     * * `better` - Better
     * * `worse` - Worse
     * * `flat` - Flat
     * * `learning` - Learning
     * * `unknown` - Unknown */
    state: HogGoalTrendDirectionEnumApi
    /**
     * Most recent complete-period value.
     * @nullable
     */
    value: number | null
    /** Funnel conversion is a fraction from zero to one.
     *
     * * `count` - Count
     * * `percent` - Percent */
    unit?: HogGoalTrendUnitEnumApi | null
    /**
     * Calibration periods needed while learning.
     * @minimum 0
     */
    periods_needed?: number
    /**
     * Usable calibration periods while learning.
     * @minimum 0
     */
    periods_have?: number
    /** Period measured by the latest check. */
    window: HogGoalWindowApi | null
    /** When the result was measured. */
    checked_at: string
    /** Why there is no comparison yet. */
    reason?: string
}

export interface HogGoalApi {
    /** Goal ID. */
    id: string
    /** What the goal asks for, in the person's words. */
    text: string
    /** Saved insight that measures the goal. */
    insight: HogGoalInsightApi
    /** Primary or secondary goal.
     *
     * * `primary` - Primary
     * * `secondary` - Secondary */
    role: HogGoalRoleEnumApi
    /** Which direction is better.
     *
     * * `up` - Higher is better
     * * `down` - Lower is better */
    better_when: HogGoalDirectionEnumApi
    /** Cadence for complete periods. */
    rhythm: HogGoalRhythmApi
    /** Revision of the goal's comparison settings. */
    revision: number
    /** Frozen normal range, once calibrated. */
    baseline: HogGoalBaselineApi | null
    /** Whether the person asked to refresh the normal range. */
    baseline_requested: boolean
    /** Latest complete-period comparison. */
    trend: HogGoalTrendApi | null
    /** Consecutive complete periods within the normal range. */
    flat_periods: number
    /**
     * Identity of the current sustained trend.
     * @nullable
     */
    episode: string | null
    /** A comparison period the person may choose.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    suggested_rhythm: CalendarUnitEnumApi | null
}

/**
 * * `owner_said` - Stated by the owner
 * * `data` - Found in data
 */
export type HogFactOriginEnumApi = (typeof HogFactOriginEnumApi)[keyof typeof HogFactOriginEnumApi]

export const HogFactOriginEnumApi = {
    OwnerSaid: 'owner_said',
    Data: 'data',
} as const

export interface HogFactSourceApi {
    /** Link to the evidence, or empty for a named source. */
    url: string
    /** Display name for the evidence link. */
    label: string
    /** Owner message that supplied the fact. */
    message_id?: string
}

export interface HogFactProvenanceApi {
    /** Who stated the fact, such as 'You' or 'Topic agent'. */
    author: string
    /** Channel the fact came from, such as 'user', 'chat' or a connection name. */
    via: string
    /** When the fact was stated. */
    at: string
    /** Where the fact came from.
     *
     * * `owner_said` - Stated by the owner
     * * `data` - Found in data */
    fact_origin?: HogFactOriginEnumApi
    /**
     * Conversation thread the fact came from.
     * @nullable
     */
    thread?: string | null
    /** Evidence link, when the agent attached one. */
    source?: HogFactSourceApi
}

export interface HogFactApi {
    /** Fact ID. */
    id: string
    /** The fact, as one sentence. */
    text: string
    /** Who stated the fact, where and when. */
    provenance: HogFactProvenanceApi
    /**
     * ID of the newer fact that replaces this one.
     * @nullable
     */
    superseded_by: string | null
    /**
     * ID of the fact that made this one false.
     * @nullable
     */
    invalidated_by?: string | null
    /**
     * When the fact was withdrawn.
     * @nullable
     */
    withdrawn_at?: string | null
}

/**
 * Allow, Ask, or Deny for an action Hogs can enforce.
 */
export type HogRuleApiEffect = {
    Allow?:
        | 'start-follow-up'
        | 'user-reply'
        | 'topic-reply'
        | 'slack-reply'
        | 'slack-post-general'
        | 'github-reply'
        | 'linear-reply'
        | 'jira-reply'
        | 'gitlab-reply'
        | 'posthog-reply'
        | 'github-other-repositories'
        | string
    Ask?:
        | 'start-follow-up'
        | 'user-reply'
        | 'topic-reply'
        | 'slack-reply'
        | 'slack-post-general'
        | 'github-reply'
        | 'linear-reply'
        | 'jira-reply'
        | 'gitlab-reply'
        | 'posthog-reply'
        | 'github-other-repositories'
        | string
    Deny?:
        | 'start-follow-up'
        | 'user-reply'
        | 'topic-reply'
        | 'slack-reply'
        | 'slack-post-general'
        | 'github-reply'
        | 'linear-reply'
        | 'jira-reply'
        | 'gitlab-reply'
        | 'posthog-reply'
        | 'github-other-repositories'
        | string
}

export interface HogRuleApi {
    /** Rule ID. */
    id: string
    /** The rule, in the person's words. */
    text: string
    /** Allow, Ask, or Deny for an action Hogs can enforce. */
    effect: HogRuleApiEffect
    /**
     * Task whose approval set the permission.
     * @nullable
     */
    from_task: string | null
    /** When the permission was set. */
    created_at: string
}

/**
 * * `Allow` - Allow
 * * `Ask` - Ask
 * * `Deny` - Deny
 */
export type HogPermissionValueEnumApi = (typeof HogPermissionValueEnumApi)[keyof typeof HogPermissionValueEnumApi]

export const HogPermissionValueEnumApi = {
    Allow: 'Allow',
    Ask: 'Ask',
    Deny: 'Deny',
} as const

export interface HogPermissionRowApi {
    /** Stable permission key. */
    key: string
    /** Action label to show to the person. */
    label: string
    /** Permission before group overrides.
     *
     * * `Allow` - Allow
     * * `Ask` - Ask
     * * `Deny` - Deny */
    value: HogPermissionValueEnumApi
    /** Permission that applies now, including group overrides.
     *
     * * `Allow` - Allow
     * * `Ask` - Ask
     * * `Deny` - Deny */
    effective_value: HogPermissionValueEnumApi
    /** Permission when unset.
     *
     * * `Allow` - Allow
     * * `Ask` - Ask
     * * `Deny` - Deny */
    default: HogPermissionValueEnumApi
    /** Repository names covered by this permission. */
    detail?: string[]
    /** Explanation to display next to this permission. */
    note?: string
    /** Whether this permission is managed somewhere else. */
    locked?: boolean
}

export interface HogPermissionGroupApi {
    /** Stable permission group key. */
    key: string
    /** Group heading to show to the person. */
    label: string
    /** Permissions in display order. */
    rows: HogPermissionRowApi[]
    /** Settings link for the connected service. */
    href?: string
}

export interface HogContextSourceApi {
    /** Source link ID. */
    id: string
    /** Connection that owns the source, such as 'posthog' or 'github'. */
    connection: string
    /** Kind of source, such as 'dashboard', 'insight' or 'repository'. */
    kind: string
    /** Identifier of the source in its connection. */
    key: string
    /** Display name of the source. */
    label: string
}

/**
 * * `not_enabled_in_project` - Not Enabled In Project
 * * `not_connected` - Not Connected
 * * `needs_reconnect` - Needs Reconnect
 * * `connected` - Connected
 */
export type HogsMcpServerStateEnumApi = (typeof HogsMcpServerStateEnumApi)[keyof typeof HogsMcpServerStateEnumApi]

export const HogsMcpServerStateEnumApi = {
    NotEnabledInProject: 'not_enabled_in_project',
    NotConnected: 'not_connected',
    NeedsReconnect: 'needs_reconnect',
    Connected: 'connected',
} as const

export interface HogsMcpServerApi {
    /** ID to use when requesting this service. */
    id: string
    /** Service name. */
    name: string
    /** Connection status for this person and project.
     *
     * * `not_enabled_in_project` - Not Enabled In Project
     * * `not_connected` - Not Connected
     * * `needs_reconnect` - Needs Reconnect
     * * `connected` - Connected */
    state: HogsMcpServerStateEnumApi
    /** Where this Hog can use the connection: chat, tasks, watches, or routines. */
    usable_by: string[]
    /** Link to the service connection settings. */
    href: string
}

/**
 * * `measurement` - Measurement
 * * `check` - Check
 */
export type HogsGoalStatusSourceEnumApi = (typeof HogsGoalStatusSourceEnumApi)[keyof typeof HogsGoalStatusSourceEnumApi]

export const HogsGoalStatusSourceEnumApi = {
    Measurement: 'measurement',
    Check: 'check',
} as const

export interface HogGoalComparisonApi {
    /** Measured period representing the normal range. */
    before: HogGoalSampleApi
    /** Completed window that triggered research. */
    after: HogGoalSampleApi
}

export interface HogsGoalMeasurementApi {
    /**
     * When the outcome was measured.
     * @nullable
     */
    at: string | null
    /** Periods measured before and after the change. */
    comparison: HogGoalComparisonApi | null
    /** Summary of the measured outcome. */
    text: string
    /** Finding this measurement replaces. */
    supersedes_finding: string
    /** Proposal this measurement checks. */
    proposal_id: string
}

export interface HogsGoalStatusProposalApi {
    /** ID of the open proposal. */
    id: string
    /** Change the Hog proposes. */
    step: string
    /** Current status of the proposal. */
    status: string
    /**
     * When the change went live.
     * @nullable
     */
    live_at: string | null
    /**
     * Link to the pull request.
     * @nullable
     */
    pr_url: string | null
    /**
     * Saved fact describing the outcome.
     * @nullable
     */
    outcome_fact: string | null
}

export interface HogsGoalStatusQuestionApi {
    /** Question about this goal. */
    question: string
    /** Current status of the question. */
    status: string
}

export interface HogsGoalStatusApi {
    /** What the goal aims to improve or protect. */
    goal: string
    /**
     * Name of the saved insight.
     * @nullable
     */
    insight: string | null
    /** Latest source of goal status.
     *
     * * `measurement` - Measurement
     * * `check` - Check */
    current: HogsGoalStatusSourceEnumApi
    /** Latest goal check. */
    last_check: HogGoalTrendApi | null
    /** Latest measurement after a change. */
    last_measurement: HogsGoalMeasurementApi | null
    /** Recent proposals for the goal. */
    proposals: HogsGoalStatusProposalApi[]
    /** Recent questions about the goal. */
    questions: HogsGoalStatusQuestionApi[]
}

export interface HogsOpenProposalApi {
    /** ID of the open proposal. */
    id: string
    /** Change the Hog proposes. */
    step: string
}

/**
 * * `open` - Open
 * * `resolved` - Resolved
 * * `closed` - Closed
 */
export type HogNeedStatusEnumApi = (typeof HogNeedStatusEnumApi)[keyof typeof HogNeedStatusEnumApi]

export const HogNeedStatusEnumApi = {
    Open: 'open',
    Resolved: 'resolved',
    Closed: 'closed',
} as const

/**
 * * `primary` - primary
 * * `default` - default
 * * `quiet` - quiet
 */
export type EmphasisEnumApi = (typeof EmphasisEnumApi)[keyof typeof EmphasisEnumApi]

export const EmphasisEnumApi = {
    Primary: 'primary',
    Default: 'default',
    Quiet: 'quiet',
} as const

/**
 * * `text` - text
 * * `note` - note
 * * `draft` - draft
 * * `repository` - repository
 * * `model` - model
 * * `amount` - amount
 */
export type InputEnumApi = (typeof InputEnumApi)[keyof typeof InputEnumApi]

export const InputEnumApi = {
    Text: 'text',
    Note: 'note',
    Draft: 'draft',
    Repository: 'repository',
    Model: 'model',
    Amount: 'amount',
} as const

/**
 * * `scout` - scout
 * * `workflow` - workflow
 */
export type HogNeedMcpGrantAgentEnumApi = (typeof HogNeedMcpGrantAgentEnumApi)[keyof typeof HogNeedMcpGrantAgentEnumApi]

export const HogNeedMcpGrantAgentEnumApi = {
    Scout: 'scout',
    Workflow: 'workflow',
} as const

export interface HogNeedMcpGrantApi {
    /** Server to share using the signed-in member's connection. */
    gateway_server_id: string
    /** Built-in agent receiving the grant.
     *
     * * `scout` - scout
     * * `workflow` - workflow */
    agent: HogNeedMcpGrantAgentEnumApi
}

export interface HogNeedOptionApi {
    /** Option ID. Send this exact value to answer the card. */
    id: string
    /** Label shown on the card. */
    label: string
    /** Button emphasis on the card.
     *
     * * `primary` - primary
     * * `default` - default
     * * `quiet` - quiet */
    emphasis: EmphasisEnumApi
    /** More detail about what this option does. */
    hint?: string
    /** Value the person enters or selects, if any.
     *
     * * `text` - text
     * * `note` - note
     * * `draft` - draft
     * * `repository` - repository
     * * `model` - model
     * * `amount` - amount */
    input: InputEnumApi | null
    /** Whether the person must use the card directly. */
    person_only: boolean
    /** Native connection authorization link, if needed. */
    href?: string
    /** Initial text for a draft input. */
    default_text?: string
    /** Team grant to apply after the person agrees. */
    mcp_grant?: HogNeedMcpGrantApi
}

/**
 * * `Todo` - To do
 * * `InProgress` - In progress
 * * `NeedsYou` - Needs you
 * * `Done` - Done
 */
export type HogTaskColumnEnumApi = (typeof HogTaskColumnEnumApi)[keyof typeof HogTaskColumnEnumApi]

export const HogTaskColumnEnumApi = {
    Todo: 'Todo',
    InProgress: 'InProgress',
    NeedsYou: 'NeedsYou',
    Done: 'Done',
} as const

export interface HogNeedResolutionApi {
    /** ID of the chosen option. */
    option: string
    /** What happened after the choice. */
    message: string
    /** Person message that answered this card. */
    answer_message_id?: string
    /** Typed answer when no chat message was created. */
    answer_text?: string
    /** Related board task after the choice. */
    task_id?: string
    /** Column of the related task when the answer was saved.
     *
     * * `Todo` - To do
     * * `InProgress` - In progress
     * * `NeedsYou` - Needs you
     * * `Done` - Done */
    task_column?: HogTaskColumnEnumApi
}

/**
 * * `answered` - Answered
 * * `covered` - Covered
 * * `withdrawn` - Withdrawn
 * * `closed` - Closed
 */
export type HogNeedClosureStateEnumApi = (typeof HogNeedClosureStateEnumApi)[keyof typeof HogNeedClosureStateEnumApi]

export const HogNeedClosureStateEnumApi = {
    Answered: 'answered',
    Covered: 'covered',
    Withdrawn: 'withdrawn',
    Closed: 'closed',
} as const

export interface HogNeedClosureApi {
    state: HogNeedClosureStateEnumApi
    /** One line explaining why the request no longer waits for a reply. */
    reason: string
    /** When the request closed. */
    at: string
    /** The chosen option when answered. */
    option?: string
}

export interface HogOpenRequestApi {
    /** Card ID shared by the main timeline and Needs you. */
    id: string
    /** Kind of question or decision, such as approval for a task waiting to start. */
    kind: string
    /** Question shown in chat. Task and goal research questions are capped at 200 characters. */
    question: string
    /** Optional Markdown with what the task or Scout checked. */
    details?: string
    /** Current status of the card.
     *
     * * `open` - Open
     * * `resolved` - Resolved
     * * `closed` - Closed */
    status: HogNeedStatusEnumApi
    /** ID of the work that produced the card. */
    source: string
    /** When the card appeared. */
    opened_at: string
    /** Choices and inputs accepted for this request. */
    options: HogNeedOptionApi[]
    /** The recorded choice and what happened. */
    resolution?: HogNeedResolutionApi
    /** The final state of the request. */
    closure?: HogNeedClosureApi
    /** History thread that contains this request card. */
    message_id: string
}

export interface HogsLinkedRoutineApi {
    /** ID of the routine in this Hog. */
    id: string
    /** Routine name. */
    name: string
    /** System that runs the routine. */
    backend: string
    /** ID of the routine in its system. */
    external_id: string
    /** When the routine runs. */
    trigger: string
}

export interface HogScoutReportApi {
    /** Report ID. */
    id: string
    /** Report title. */
    title: string
    /** Report summary. */
    summary: string
    /** When the scout filed the report. */
    filed_at: string
}

export interface HogScoutApi {
    /** Scout ID. */
    id: string
    /** Skill the scout runs. */
    skill_name: string
    /** Display name of the scout. */
    name: string
    /** Whether the scout runs. */
    enabled: boolean
    /** Reports the scout filed. */
    reports: HogScoutReportApi[]
}

export interface HogsGitHubContextApi {
    /** Whether the person has a GitHub connection. */
    connected: boolean
    /** Whether GitHub repository lookup failed. */
    unavailable: boolean
    /** Repositories the person can link. */
    repositories: string[]
}

export interface HogsWorkflowMcpToolApi {
    /** Exact name of the tool. */
    name: string
    /** JSON Schema for the tool arguments. */
    input_schema: unknown
    /** Whether the workflow agent has approval to call this tool. */
    status: string
}

export interface HogsWorkflowMcpServerApi {
    /** Service name. */
    name: string
    /** ID to use in the workflow step. */
    gateway_server_id: string
    /** Whether the workflow agent can use the service. */
    status: string
    /** Available tools and their approvals. */
    tools?: HogsWorkflowMcpToolApi[]
}

export interface HogsWorkflowMcpApi {
    /** Workflow access for the selected service. */
    servers: HogsWorkflowMcpServerApi[]
}

export interface HogsFileTextApi {
    /** The file path in the Hog. */
    path: string
    /** The file revision this text comes from. */
    revision: number
    /** Up to 16,000 characters of the file, starting at the offset. */
    text: string
    /**
     * Pass this as offset to read the next part. Null when the file ends here.
     * @nullable
     */
    next_offset: number | null
}

export interface HogsTopicContextApi {
    /** Goals saved for this Hog. */
    goals: HogGoalApi[]
    /** Facts saved for this Hog. */
    facts: HogFactApi[]
    /** Compatibility list of saved permissions. */
    rules: HogRuleApi[]
    /** Current permissions and the keys used to set them. */
    permissions: HogPermissionGroupApi[]
    /** Resources linked to this Hog. */
    context_sources: HogContextSourceApi[]
    /** External service connection status. */
    mcp_servers: HogsMcpServerApi[]
    /** Latest status for each goal. */
    goal_status: HogsGoalStatusApi[]
    /** Proposals waiting for a decision. */
    open_proposals: HogsOpenProposalApi[]
    /** Requests waiting for the person, in queue order. */
    open_requests: HogOpenRequestApi[]
    /** Workflows linked to this Hog. */
    routines: HogsLinkedRoutineApi[]
    /** Paths to recent routine results, newest first. */
    routine_results: string[]
    /** Paths to files saved in this Hog. */
    files: string[]
    /** Watches and their recent reports. */
    scouts: HogScoutApi[]
    /** Repositories available to the Hog conversation. */
    github?: HogsGitHubContextApi
    /** Workflow tools for the requested service. */
    workflow_mcp?: HogsWorkflowMcpApi
    /** Text of the requested routine result. */
    routine_result?: HogsFileTextApi
}

export interface HogsTopicDetailsApi {
    readonly id: string
    /** @maxLength 255 */
    title: string
    mission: string
    /** @nullable */
    readonly conversation_id: string | null
    readonly created_at: string
    readonly context: HogsTopicContextApi
}

/**
 * * `mission` - mission
 * * `goal` - goal
 * * `fact` - fact
 * * `connector` - connector
 * * `repository_access` - repository access
 * * `posthog_access` - PostHog access
 */
export type HogsContextKindEnumApi = (typeof HogsContextKindEnumApi)[keyof typeof HogsContextKindEnumApi]

export const HogsContextKindEnumApi = {
    Mission: 'mission',
    Goal: 'goal',
    Fact: 'fact',
    Connector: 'connector',
    RepositoryAccess: 'repository_access',
    PosthogAccess: 'posthog_access',
} as const

/**
 * * `chat` - chat
 * * `tasks` - tasks
 * * `watches` - watches
 * * `routines` - routines
 */
export type ConnectorForEnumApi = (typeof ConnectorForEnumApi)[keyof typeof ConnectorForEnumApi]

export const ConnectorForEnumApi = {
    Chat: 'chat',
    Tasks: 'tasks',
    Watches: 'watches',
    Routines: 'routines',
} as const

export interface HogsContextAddApi {
    /** Save context or ask the person for connector, repository, or PostHog access.
     *
     * * `mission` - mission
     * * `goal` - goal
     * * `fact` - fact
     * * `connector` - connector
     * * `repository_access` - repository access
     * * `posthog_access` - PostHog access */
    kind: HogsContextKindEnumApi
    /** Required for a fact. Use owner_said for what the person just told you, or data for what you found.
     *
     * * `owner_said` - Stated by the owner
     * * `data` - Found in data */
    origin?: HogFactOriginEnumApi
    /** Use true only if the person just shared a fact and asked for nothing else. */
    fact_only?: boolean
    /** For a connection request, give the service ID from the Hog's connection status list. */
    connector_server_id?: string
    /** Where the connection is needed. Use watches or routines only for work that runs in the background.
     *
     * * `chat` - chat
     * * `tasks` - tasks
     * * `watches` - watches
     * * `routines` - routines */
    connector_for?: ConnectorForEnumApi
    /**
     * For a mission, name the area to own in one sentence of at most 120 characters. Save limits separately. For a goal, use one clause of at most 90 characters without numbers. For other kinds, enter the context sentence or GitHub repository as owner/repository. Leave it empty for a connection request. For PostHog access, use the write area ID.
     * @maxLength 500
     */
    text: string
    /**
     * Fact only: the link to the evidence for the fact, such as the URL of the insight, experiment, recording or pull request you read it from.
     * @maxLength 1000
     */
    source_url?: string
    /**
     * Fact only: the name of the evidence, such as the insight name or a source the person named. A name without a URL is enough.
     * @maxLength 120
     */
    source_label?: string
    /**
     * Required for a goal. Find or create a saved insight and give its short ID.
     * @maxLength 12
     */
    insight_short_id?: string
    /** Required for a goal. Use up if a higher value is better or down if a lower value is better.
     *
     * * `up` - Higher is better
     * * `down` - Lower is better */
    better_when?: HogGoalDirectionEnumApi
    /** Required for a goal. Choose primary or secondary.
     *
     * * `primary` - Primary
     * * `secondary` - Secondary */
    role?: HogGoalRoleEnumApi
    /** Goal only: use day, week, or month if the person asked for it. Otherwise omit it.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period?: CalendarUnitEnumApi
}

export interface HogsContextApi {
    kind: string
    id: string
    text: string
}

/**
 * Command kind.
 */
export type HogSetMissionCommandApiKind = (typeof HogSetMissionCommandApiKind)[keyof typeof HogSetMissionCommandApiKind]

export const HogSetMissionCommandApiKind = {
    SetMission: 'SetMission',
} as const

/**
 * Change the mission.
 */
export interface HogSetMissionCommandApi {
    /** New mission in the person's own words. Keep their pronouns, such as tell me. Use you if addressing them. Never refer to them as the owner. */
    mission: string
    /**
     * Mission the person edited. A different current mission rejects the change.
     * @nullable
     */
    expected?: string | null
    /** Command kind. */
    kind: HogSetMissionCommandApiKind
}

/**
 * Command kind.
 */
export type HogEditGoalCommandApiKind = (typeof HogEditGoalCommandApiKind)[keyof typeof HogEditGoalCommandApiKind]

export const HogEditGoalCommandApiKind = {
    EditGoal: 'EditGoal',
} as const

/**
 * Save a goal’s text, insight, direction, and optional new rhythm together.
 */
export interface HogEditGoalCommandApi {
    /** Goal ID. */
    goal: string
    /**
     * One clause describing the goal, without numbers.
     * @maxLength 90
     */
    text: string
    /**
     * Short ID of a saved insight in the project.
     * @maxLength 12
     */
    insight_short_id: string
    better_when: HogGoalDirectionEnumApi
    /** New period chosen by the person.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period?: CalendarUnitEnumApi | null
    /** Command kind. */
    kind: HogEditGoalCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetGoalRoleCommandApiKind =
    (typeof HogSetGoalRoleCommandApiKind)[keyof typeof HogSetGoalRoleCommandApiKind]

export const HogSetGoalRoleCommandApiKind = {
    SetGoalRole: 'SetGoalRole',
} as const

/**
 * Promote a goal and demote the previous primary.
 */
export interface HogSetGoalRoleCommandApi {
    /** Goal ID. */
    goal: string
    /** The role for this goal.
     *
     * * `primary` - Primary
     * * `secondary` - Secondary */
    role: HogGoalRoleEnumApi
    /** Command kind. */
    kind: HogSetGoalRoleCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetGoalRhythmCommandApiKind =
    (typeof HogSetGoalRhythmCommandApiKind)[keyof typeof HogSetGoalRhythmCommandApiKind]

export const HogSetGoalRhythmCommandApiKind = {
    SetGoalRhythm: 'SetGoalRhythm',
} as const

/**
 * Set the goal's comparison period.
 */
export interface HogSetGoalRhythmCommandApi {
    /** Goal ID. */
    goal: string
    /** Period chosen by the person.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period: CalendarUnitEnumApi
    /** Command kind. */
    kind: HogSetGoalRhythmCommandApiKind
}

/**
 * Command kind.
 */
export type HogRemoveGoalCommandApiKind = (typeof HogRemoveGoalCommandApiKind)[keyof typeof HogRemoveGoalCommandApiKind]

export const HogRemoveGoalCommandApiKind = {
    RemoveGoal: 'RemoveGoal',
} as const

/**
 * Remove a goal and promote a replacement if needed.
 */
export interface HogRemoveGoalCommandApi {
    /** Goal ID. */
    goal: string
    /**
     * Secondary goal to promote.
     * @nullable
     */
    promote?: string | null
    /** Command kind. */
    kind: HogRemoveGoalCommandApiKind
}

/**
 * Command kind.
 */
export type HogDismissGoalRhythmCommandApiKind =
    (typeof HogDismissGoalRhythmCommandApiKind)[keyof typeof HogDismissGoalRhythmCommandApiKind]

export const HogDismissGoalRhythmCommandApiKind = {
    DismissGoalRhythm: 'DismissGoalRhythm',
} as const

/**
 * Dismiss the current rhythm suggestion.
 */
export interface HogDismissGoalRhythmCommandApi {
    /** Goal ID. */
    goal: string
    /** Command kind. */
    kind: HogDismissGoalRhythmCommandApiKind
}

/**
 * Command kind.
 */
export type HogAcceptGoalBaselineCommandApiKind =
    (typeof HogAcceptGoalBaselineCommandApiKind)[keyof typeof HogAcceptGoalBaselineCommandApiKind]

export const HogAcceptGoalBaselineCommandApiKind = {
    AcceptGoalBaseline: 'AcceptGoalBaseline',
} as const

/**
 * Use recent complete periods to learn a new normal range.
 */
export interface HogAcceptGoalBaselineCommandApi {
    /** Goal ID. */
    goal: string
    /** Command kind. */
    kind: HogAcceptGoalBaselineCommandApiKind
}

/**
 * Command kind.
 */
export type HogRemoveFactCommandApiKind = (typeof HogRemoveFactCommandApiKind)[keyof typeof HogRemoveFactCommandApiKind]

export const HogRemoveFactCommandApiKind = {
    RemoveFact: 'RemoveFact',
} as const

/**
 * Remove a fact.
 */
export interface HogRemoveFactCommandApi {
    /** Fact to remove. */
    fact: string
    /** Command kind. */
    kind: HogRemoveFactCommandApiKind
}

/**
 * Command kind.
 */
export type HogRestoreFactCommandApiKind =
    (typeof HogRestoreFactCommandApiKind)[keyof typeof HogRestoreFactCommandApiKind]

export const HogRestoreFactCommandApiKind = {
    RestoreFact: 'RestoreFact',
} as const

/**
 * Restore a removed fact.
 */
export interface HogRestoreFactCommandApi {
    /** Fact to restore. */
    fact: string
    /** Command kind. */
    kind: HogRestoreFactCommandApiKind
}

/**
 * Command kind.
 */
export type HogRemoveContextSourceCommandApiKind =
    (typeof HogRemoveContextSourceCommandApiKind)[keyof typeof HogRemoveContextSourceCommandApiKind]

export const HogRemoveContextSourceCommandApiKind = {
    RemoveContextSource: 'RemoveContextSource',
} as const

/**
 * Unlink a source.
 */
export interface HogRemoveContextSourceCommandApi {
    /** Source link to remove. */
    source: string
    /** Command kind. */
    kind: HogRemoveContextSourceCommandApiKind
}

/**
 * Command kind.
 */
export type HogRenameTopicCommandApiKind =
    (typeof HogRenameTopicCommandApiKind)[keyof typeof HogRenameTopicCommandApiKind]

export const HogRenameTopicCommandApiKind = {
    RenameTopic: 'RenameTopic',
} as const

/**
 * Rename the Hog.
 */
export interface HogRenameTopicCommandApi {
    /** New name. */
    name: string
    /** Command kind. */
    kind: HogRenameTopicCommandApiKind
}

export interface HogIconApi {
    /** Portrait name, such as 'classic' or 'wizard'. */
    hedgehog: string
    /** Background color name, such as 'ink' or 'teal'. */
    color: string
}

/**
 * Command kind.
 */
export type HogSetTopicIconCommandApiKind =
    (typeof HogSetTopicIconCommandApiKind)[keyof typeof HogSetTopicIconCommandApiKind]

export const HogSetTopicIconCommandApiKind = {
    SetTopicIcon: 'SetTopicIcon',
} as const

/**
 * Change the portrait and color.
 */
export interface HogSetTopicIconCommandApi {
    /** New icon. */
    icon: HogIconApi
    /** Command kind. */
    kind: HogSetTopicIconCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetBudgetCommandApiKind = (typeof HogSetBudgetCommandApiKind)[keyof typeof HogSetBudgetCommandApiKind]

export const HogSetBudgetCommandApiKind = {
    SetBudget: 'SetBudget',
} as const

/**
 * Set the Hog’s weekly budget.
 */
export interface HogSetBudgetCommandApi {
    /**
     * Weekly limit of at least $1. Null means no limit.
     * @minimum 1
     * @nullable
     */
    weekly_usd: number | null
    /** Command kind. */
    kind: HogSetBudgetCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetPermissionCommandApiKind =
    (typeof HogSetPermissionCommandApiKind)[keyof typeof HogSetPermissionCommandApiKind]

export const HogSetPermissionCommandApiKind = {
    SetPermission: 'SetPermission',
} as const

/**
 * Set one permission.
 */
export interface HogSetPermissionCommandApi {
    /** Stable permission key from the Hog. */
    key: string
    /** New permission value.
     *
     * * `Allow` - Allow
     * * `Ask` - Ask
     * * `Deny` - Deny */
    value: HogPermissionValueEnumApi
    /** Linked repository names for a repository limit. */
    detail?: string[]
    /** Command kind. */
    kind: HogSetPermissionCommandApiKind
}

export type HogChatEditCommandApi =
    | HogSetMissionCommandApi
    | HogEditGoalCommandApi
    | HogSetGoalRoleCommandApi
    | HogSetGoalRhythmCommandApi
    | HogRemoveGoalCommandApi
    | HogDismissGoalRhythmCommandApi
    | HogAcceptGoalBaselineCommandApi
    | HogRemoveFactCommandApi
    | HogRestoreFactCommandApi
    | HogRemoveContextSourceCommandApi
    | HogRenameTopicCommandApi
    | HogSetTopicIconCommandApi
    | HogSetBudgetCommandApi
    | HogSetPermissionCommandApi

export interface HogChatEditApi {
    /** ID for this change. Reuse it when retrying. */
    request_id: string
    /** The change requested by the person. */
    command: HogChatEditCommandApi
}

/**
 * * `applied` - Applied
 * * `retry` - Retry
 * * `rejected` - Rejected
 * * `closed` - Closed
 */
export type HogCommandStatusEnumApi = (typeof HogCommandStatusEnumApi)[keyof typeof HogCommandStatusEnumApi]

export const HogCommandStatusEnumApi = {
    Applied: 'applied',
    Retry: 'retry',
    Rejected: 'rejected',
    Closed: 'closed',
} as const

export interface HogCommandReceiptApi {
    /** 'applied' when saved, 'retry' when busy, 'rejected' with a reason, or 'closed' for a closed request.
     *
     * * `applied` - Applied
     * * `retry` - Retry
     * * `rejected` - Rejected
     * * `closed` - Closed */
    status: HogCommandStatusEnumApi
    /** Command ID. */
    id: string
    /** Hog the command changed, when applied. */
    topic?: string
    /** Hog revision after the command, when applied. */
    revision?: number
    /** Why the command was not applied. */
    reason?: string
    /** Why the request already closed. */
    closure?: HogNeedClosureApi | null
}

export interface HogsConversationBindingApi {
    task_id: string
}

export interface HogsFileWriteApi {
    /**
     * A stable ID for this write, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'.
     * @maxLength 200
     */
    request_id: string
    /**
     * Where to save the file in the Hog, as folder and file names separated by '/', such as 'notes/summary.md'. A path that already exists gets a new revision with this text.
     * @maxLength 1024
     */
    path: string
    /**
     * The full text of the file, up to 1,000,000 characters.
     * @maxLength 1000000
     */
    text: string
}

export interface HogsFileWrittenApi {
    /** The saved file path. */
    path: string
    /** The revision this write created. */
    revision: number
}

export interface HogNeedResponseApi {
    /** Card ID the person is answering. */
    need_id: string
    /**
     * An option offered by the card.
     * @maxLength 32
     */
    option: string
}

export interface HogNeedWithdrawApi {
    /** ID of the Hog's open request. */
    need_id: string
    /**
     * One short sentence explaining why the request is stale.
     * @maxLength 200
     */
    reason: string
}

export interface HogProposalResponseApi {
    /** ID of the open proposal the person answered. */
    proposal_id: string
    /** True to approve. False to decline. */
    approve: boolean
}

/**
 * * `look_deeper` - Check the report
 * * `change_product` - Propose a product change
 * * `ask_person` - Ask a question
 */
export type HogReportStepEnumApi = (typeof HogReportStepEnumApi)[keyof typeof HogReportStepEnumApi]

export const HogReportStepEnumApi = {
    LookDeeper: 'look_deeper',
    ChangeProduct: 'change_product',
    AskPerson: 'ask_person',
} as const

/**
 * * `moves_measure` - Moves the measure
 * * `fixes_tracking` - Restores missing events
 * * `adds_data` - Adds data for a later check
 */
export type HogGoalProductEffectEnumApi = (typeof HogGoalProductEffectEnumApi)[keyof typeof HogGoalProductEffectEnumApi]

export const HogGoalProductEffectEnumApi = {
    MovesMeasure: 'moves_measure',
    FixesTracking: 'fixes_tracking',
    AddsData: 'adds_data',
} as const

export interface HogReportProductChangeApi {
    /**
     * The product change and the condition where it applies.
     * @maxLength 400
     */
    text: string
    /** What the change should do.
     *
     * * `moves_measure` - Moves the measure
     * * `fixes_tracking` - Restores missing events
     * * `adds_data` - Adds data for a later check */
    effect: HogGoalProductEffectEnumApi
    /**
     * The ID of the report being reviewed.
     * @maxLength 250
     */
    basis_id: string
}

export interface HogReportNextStepApi {
    /** Choose one follow-up to suggest.
     *
     * * `look_deeper` - Check the report
     * * `change_product` - Propose a product change
     * * `ask_person` - Ask a question */
    next_step: HogReportStepEnumApi
    /**
     * For a question or a check, give one short sentence.
     * @maxLength 200
     */
    text?: string
    /** Use for a product change. */
    product_change?: HogReportProductChangeApi
}

export interface HogReportStepReceiptApi {
    /** Whether the follow-up was accepted for this review. */
    accepted: boolean
}

export interface HogsRoutineBindApi {
    /** The ID of the PostHog workflow this topic should show as a routine. */
    workflow_id: string
    /**
     * A short name for the routine, shown in the topic's Routines.
     * @maxLength 100
     */
    name: string
    /**
     * When the routine runs, in plain words, for example 'Every day at 09:00 UTC'.
     * @maxLength 200
     */
    trigger: string
}

export interface HogsRoutineApi {
    /** The topic-local routine key. */
    id: string
    name: string
    trigger: string
    workflow_id: string
}

export interface HogsScoutStatusApi {
    scout_id: string
    enabled: boolean
}

export interface HogsScoutApi {
    id: string
    name: string
    skill_name: string
    enabled: boolean
}

export interface HogsScoutCreateApi {
    /** @maxLength 100 */
    name: string
    /** @maxLength 16000 */
    instructions: string
    /**
     * List IDs from the connection status list for services this watch needs. Each must be usable by watches.
     * @maxItems 10
     */
    connector_server_ids?: string[]
    /**
     * Give the saved insight's short ID if this Scout checks one. Goals already check their own insights.
     * @maxLength 12
     */
    insight_short_id?: string
    /**
     * Optional five-field schedule in the project's timezone. Defaults to the native scout cadence.
     * @maxLength 100
     */
    cron?: string
}

export interface HogsSourceAddApi {
    /**
     * The service that holds the source, in lowercase: 'posthog', 'github', 'slack', 'linear', 'jira', 'gitlab', or the MCP server name, such as 'notion' or 'sentry'.
     * @pattern ^[a-z0-9][a-z0-9_-]{0,63}$
     */
    connection: string
    /**
     * What the source is, in lowercase: 'dashboard', 'insight', 'flag', 'channel', 'repository', 'project', 'page', 'database' or another short noun.
     * @pattern ^[a-z0-9][a-z0-9_-]{0,39}$
     */
    kind: string
    /**
     * The ID the service uses for it, such as a channel ID, a project key or a page ID.
     * @maxLength 300
     */
    key: string
    /**
     * The name a person sees, such as '#growth' or 'Pricing'.
     * @maxLength 200
     */
    label: string
}

export interface HogsSourceApi {
    /** The service that holds the source. */
    connection: string
    /** What the source is. */
    kind: string
    /** The ID the service uses for it. */
    key: string
    /** The name a person sees. */
    label: string
}

export interface HogsTaskStartApi {
    /**
     * A stable ID for this request, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'.
     * @maxLength 200
     */
    request_id: string
    /**
     * A short title for the task.
     * @maxLength 255
     */
    title: string
    /**
     * The independent work and expected result.
     * @maxLength 16000
     */
    brief: string
    /**
     * Linked GitHub repositories, as owner/name, to clone before the task starts. Name only the ones the task needs. The task can still clone any other linked repository itself.
     * @maxItems 10
     * @items.maxLength 200
     * @items.pattern ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$
     */
    clone?: string[]
}

/**
 * * `started` - started
 * * `needs_approval` - needs_approval
 * * `budget_used` - budget used
 */
export type HogsTaskStartStatusEnumApi = (typeof HogsTaskStartStatusEnumApi)[keyof typeof HogsTaskStartStatusEnumApi]

export const HogsTaskStartStatusEnumApi = {
    Started: 'started',
    NeedsApproval: 'needs_approval',
    BudgetUsed: 'budget_used',
} as const

export interface HogsTaskStartOutcomeApi {
    /** The created board item ID. */
    item_id: string
    /**
     * The child task ID, or null while the task waits.
     * @nullable
     */
    task_id: string | null
    /**
     * The child run ID, or null while the task waits.
     * @nullable
     */
    run_id: string | null
    /** started: the task runs now. needs_approval: the task waits in Needs you for the person's approval. budget_used: the task waits in Needs you because the weekly budget is used.
     *
     * * `started` - started
     * * `needs_approval` - needs_approval
     * * `budget_used` - budget used */
    status: HogsTaskStartStatusEnumApi
    /** Why the task could not start. */
    reason?: string
}

export interface HogsTaskWaitApi {
    /**
     * A stable ID for this wait, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'.
     * @maxLength 200
     */
    request_id: string
    /**
     * Up to 20 board item IDs to wait for.
     * @maxItems 20
     */
    item_ids: string[]
}

export interface HogsTaskWaitResultApi {
    /** The wait status: waiting, resumed or cancelled. needs_approval means some selected tasks wait for the person's approval and nothing was registered; item_ids then lists only those tasks. */
    status: string
    /** The selected board item IDs. */
    item_ids: string[]
}

export interface HogStopWorkApi {
    /** A task in this Hog, or omit to stop its active work. */
    task?: string
}

/**
 * Current Scout run IDs by Hog ID, independent of the change cursor.
 */
export type HogChangesApiLiveScouts = { [key: string]: string[] }

/**
 * Last known run health, such as 'Unknown' or 'Ok'.
 */
export type HogRoutineApiHealth = string | { [key: string]: unknown }

export interface HogRoutineApi {
    /** Routine ID, such as 'workflow-<uuid>'. */
    id: string
    /** Display name of the routine. */
    name: string
    /** When the routine runs, such as 'Every day at 09:00 UTC'. */
    trigger: string
    /** System that runs the routine, such as 'posthog' or 'system'. */
    backend: string
    /** ID of the routine in its backend, such as a workflow ID. */
    external_id: string
    /** Whether the routine runs on its trigger. */
    enabled: boolean
    /** Last known run health, such as 'Unknown' or 'Ok'. */
    health: HogRoutineApiHealth
}

export interface HogBudgetLimitApi {
    /**
     * Weekly limit in US dollars. Null means no limit.
     * @minimum 0
     * @nullable
     */
    weekly_usd: number | null
}

/**
 * * `ask_first` - ask_first
 * * `allow_all` - allow_all
 */
export type PosthogChangesEnumApi = (typeof PosthogChangesEnumApi)[keyof typeof PosthogChangesEnumApi]

export const PosthogChangesEnumApi = {
    AskFirst: 'ask_first',
    AllowAll: 'allow_all',
} as const

export interface HogTopicApi {
    /** Hog ID. */
    id: string
    /** Hog name. Empty for a deleted Hog. */
    name: string
    /** What the Hog works toward. */
    mission: string
    /** When the Hog was created. */
    created_at: string
    /** Portrait and color of the Hog. */
    icon?: HogIconApi
    /** Goals under the mission. */
    goals: HogGoalApi[]
    /** Facts the Hog knows, including replaced ones. */
    facts: HogFactApi[]
    /** Rules the agent follows, in the order they were added. */
    rules: HogRuleApi[]
    /** Routines linked to the Hog. */
    routines: HogRoutineApi[]
    /** Sources linked to the Hog. */
    context_sources: HogContextSourceApi[]
    /** The Hog’s weekly budget. */
    budget: HogBudgetLimitApi
    /** Whether this Hog asks before making other PostHog changes.
     *
     * * `ask_first` - ask_first
     * * `allow_all` - allow_all */
    posthog_changes: PosthogChangesEnumApi
}

export interface HogGoalEvidenceApi {
    /** Measurement shown in the evidence row. */
    what: string
    /** Windows compared. */
    period: string
    /** Value before. */
    before: number
    /** Value after. */
    after: number
    /**
     * Measured gap from the frozen row.
     * @nullable
     */
    gap: number | null
    /** Unit of the frozen row: ratio, count, or value. */
    unit: string
    /** Frozen segment row. */
    segment_row_id: string
    /** Saved insight short ID. */
    query: string
}

/**
 * Possible effect by secondary goal ID.
 */
export type HogGoalIdeaApiSecondaryEffects = { [key: string]: 'none' | 'may improve' | 'may worsen' }

export interface HogGoalIdeaApi {
    /** How Hogs routes the idea: ask_person, look_deeper, or change_product. */
    kind: string
    /** Suggested action. */
    step: string
    /** Frozen segment key. */
    segment_key: string
    /** Observed size of the gap on the frozen row. */
    gap: number
    /** Unit of the observed gap: ratio, count, or value. */
    gap_unit: string
    /** Person-facing explanation of what the proposed change would do. */
    gap_label: string
    /** What a proposed product change is intended to do.
     *
     * * `moves_measure` - Moves the measure
     * * `fixes_tracking` - Restores missing events
     * * `adds_data` - Adds data for a later check */
    effect?: HogGoalProductEffectEnumApi
    /** Possible effect by secondary goal ID. */
    secondary_effects: HogGoalIdeaApiSecondaryEffects
}

/**
 * * `open` - open
 * * `answered` - answered
 * * `dismissed` - dismissed
 */
export type QuestionStatusEnumApi = (typeof QuestionStatusEnumApi)[keyof typeof QuestionStatusEnumApi]

export const QuestionStatusEnumApi = {
    Open: 'open',
    Answered: 'answered',
    Dismissed: 'dismissed',
} as const

/**
 * * `held` - held
 * * `started` - started
 * * `dismissed` - dismissed
 */
export type HogGoalFindingCheckStatusEnumApi =
    (typeof HogGoalFindingCheckStatusEnumApi)[keyof typeof HogGoalFindingCheckStatusEnumApi]

export const HogGoalFindingCheckStatusEnumApi = {
    Held: 'held',
    Started: 'started',
    Dismissed: 'dismissed',
} as const

/**
 * * `yes` - yes
 * * `partly` - partly
 * * `no` - no
 */
export type AnsweredEnumApi = (typeof AnsweredEnumApi)[keyof typeof AnsweredEnumApi]

export const AnsweredEnumApi = {
    Yes: 'yes',
    Partly: 'partly',
    No: 'no',
} as const

/**
 * * `data` - Data
 * * `owner_statement` - Owner statement
 * * `both` - Data and an owner statement
 */
export type HogResearchBasisEnumApi = (typeof HogResearchBasisEnumApi)[keyof typeof HogResearchBasisEnumApi]

export const HogResearchBasisEnumApi = {
    Data: 'data',
    OwnerStatement: 'owner_statement',
    Both: 'both',
} as const

export interface HogResearchTaskResultApi {
    /** Short conclusion from the follow-up check. */
    conclusion: string
    /** The task's own unverified work, in Markdown. */
    details: string
    /** How much the check answered.
     *
     * * `yes` - yes
     * * `partly` - partly
     * * `no` - no */
    answered: AnsweredEnumApi
    /** Evidence for the conclusion.
     *
     * * `data` - Data
     * * `owner_statement` - Owner statement
     * * `both` - Data and an owner statement */
    basis?: HogResearchBasisEnumApi
}

export interface HogGoalFindingApi {
    /** Research trigger. */
    trigger_id: string
    /** Goal researched. */
    goal_id: string
    /** Signals Scout run. */
    scout_run_id: string
    /** What the Scout found. */
    finding: string
    /** The Scout's qualitative explanation. */
    cause: string
    /** Evidence supporting the finding. */
    evidence: HogGoalEvidenceApi[]
    /** What the evidence does not establish. */
    not_proven: string
    /**
     * The Scout's optional supporting reasoning, in Markdown.
     * @maxLength 600
     */
    details?: string
    /** Optional suggested action. */
    idea: HogGoalIdeaApi | null
    /**
     * Linked Inbox report, when verified.
     * @nullable
     */
    report_id: string | null
    question_status?: QuestionStatusEnumApi
    answer_fact_id?: string
    research_task_id?: string
    check_status?: HogGoalFindingCheckStatusEnumApi
    check_reason?: string
    /** Research queued in response to this finding. */
    continuation_id?: string
    route_reason?: string
    /** Result from a follow-up check. */
    research_result?: HogResearchTaskResultApi
}

/**
 * * `open` - open
 * * `declined` - declined
 * * `approved` - approved
 * * `ready` - ready
 * * `completed` - completed
 * * `closed` - closed
 */
export type HogGoalProposalStatusEnumApi =
    (typeof HogGoalProposalStatusEnumApi)[keyof typeof HogGoalProposalStatusEnumApi]

export const HogGoalProposalStatusEnumApi = {
    Open: 'open',
    Declined: 'declined',
    Approved: 'approved',
    Ready: 'ready',
    Completed: 'completed',
    Closed: 'closed',
} as const

/**
 * * `change_ready` - change_ready
 * * `no_change` - no_change
 * * `blocked` - blocked
 * * `incomplete` - incomplete
 */
export type HogBuildTaskResultOutcomeEnumApi =
    (typeof HogBuildTaskResultOutcomeEnumApi)[keyof typeof HogBuildTaskResultOutcomeEnumApi]

export const HogBuildTaskResultOutcomeEnumApi = {
    ChangeReady: 'change_ready',
    NoChange: 'no_change',
    Blocked: 'blocked',
    Incomplete: 'incomplete',
} as const

/**
 * * `open` - open
 * * `merged` - merged
 * * `closed` - closed
 */
export type PullRequestStateEnumApi = (typeof PullRequestStateEnumApi)[keyof typeof PullRequestStateEnumApi]

export const PullRequestStateEnumApi = {
    Open: 'open',
    Merged: 'merged',
    Closed: 'closed',
} as const

export interface HogBuildTaskResultApi {
    /** What the implementation run produced.
     *
     * * `change_ready` - change_ready
     * * `no_change` - no_change
     * * `blocked` - blocked
     * * `incomplete` - incomplete */
    outcome: HogBuildTaskResultOutcomeEnumApi
    /** Why the change is blocked, incomplete, or unnecessary. */
    reason?: string
    /** The task's supporting work, in Markdown. */
    details?: string
    /** Verified GitHub pull request for a change ready for review. */
    pr_url?: string
    /** Pull request merge state, separate from deployment.
     *
     * * `open` - open
     * * `merged` - merged
     * * `closed` - closed */
    pull_request_state?: PullRequestStateEnumApi
}

/**
 * Possible effect by secondary goal ID.
 */
export type HogGoalProposalApiSecondaryEffects = { [key: string]: 'none' | 'may improve' | 'may worsen' }

export interface HogGoalProposalApi {
    /** How Hogs routes the idea: ask_person, look_deeper, or change_product. */
    kind: string
    /** Suggested action. */
    step: string
    /** Frozen segment key. */
    segment_key: string
    /**
     * Observed gap for a goal proposal.
     * @nullable
     */
    gap: number | null
    /** Unit of the observed gap: ratio, count, or value. */
    gap_unit: string
    /** Person-facing explanation of what the proposed change would do. */
    gap_label: string
    /** What a proposed product change is intended to do.
     *
     * * `moves_measure` - Moves the measure
     * * `fixes_tracking` - Restores missing events
     * * `adds_data` - Adds data for a later check */
    effect?: HogGoalProductEffectEnumApi
    /** Possible effect by secondary goal ID. */
    secondary_effects: HogGoalProposalApiSecondaryEffects
    /** Proposal ID. */
    id: string
    /** Research trigger. */
    trigger_id: string
    /**
     * Goal that prompted the proposal, if any.
     * @nullable
     */
    goal_id: string | null
    /**
     * Goal revision used by a goal proposal.
     * @nullable
     */
    goal_revision: number | null
    /** Comparison for a goal proposal. */
    comparison: HogGoalComparisonApi | null
    /**
     * Linked repository scope, once selected.
     * @nullable
     */
    where: string | null
    /** Review, implementation and live status.
     *
     * * `open` - open
     * * `declined` - declined
     * * `approved` - approved
     * * `ready` - ready
     * * `completed` - completed
     * * `closed` - closed */
    status: HogGoalProposalStatusEnumApi
    /**
     * Board task that implements the proposal.
     * @nullable
     */
    task_id: string | null
    /**
     * Fact saved on live confirmation.
     * @nullable
     */
    outcome_fact_id: string | null
    /** Successful completion time. */
    completed_at?: string
    /** When the person confirmed the change was live. */
    live_at?: string
    /** Latest implementation run result. */
    build_result?: HogBuildTaskResultApi
    /** Main chat event for the implementation result. */
    result_thread?: string
    /** Trigger that measures the result. */
    measure_trigger?: string
}

export interface HogGoalScoutRunApi {
    /** Submission, execution or accounting state. */
    state: string
    /** When the Hog requested a run. */
    submitted_at: string
    /**
     * Tasks run identified by reconciliation.
     * @nullable
     */
    task_run_id: string | null
}

/**
 * * `recover` - Recover
 * * `explain` - Explain
 * * `opportunity` - Opportunity
 * * `measure` - Measure
 */
export type HogGoalResearchModeEnumApi = (typeof HogGoalResearchModeEnumApi)[keyof typeof HogGoalResearchModeEnumApi]

export const HogGoalResearchModeEnumApi = {
    Recover: 'recover',
    Explain: 'explain',
    Opportunity: 'opportunity',
    Measure: 'measure',
} as const

/**
 * * `pending` - Pending
 * * `submitted` - Submitted
 * * `no_finding` - No finding
 * * `failed` - Failed
 * * `stopped` - Stopped
 * * `record_refused` - Record refused
 */
export type HogGoalResearchStatusEnumApi =
    (typeof HogGoalResearchStatusEnumApi)[keyof typeof HogGoalResearchStatusEnumApi]

export const HogGoalResearchStatusEnumApi = {
    Pending: 'pending',
    Submitted: 'submitted',
    NoFinding: 'no_finding',
    Failed: 'failed',
    Stopped: 'stopped',
    RecordRefused: 'record_refused',
} as const

export interface HogGoalSegmentApi {
    /** Stable key for the segment. */
    id: string
    /** Property used to split the insight. */
    property: string
    /** Exact scalar value of the property. */
    value: unknown
    /**
     * Segment value in the reference window.
     * @nullable
     */
    before: number | null
    /**
     * Segment value in the research window.
     * @nullable
     */
    after: number | null
    /**
     * Segment funnel entrants in the reference window.
     * @nullable
     */
    before_entrants: number | null
    /**
     * Segment funnel entrants in the research window.
     * @nullable
     */
    after_entrants: number | null
    /**
     * Segment funnel conversions in the reference window.
     * @nullable
     */
    before_converted: number | null
    /**
     * Segment funnel conversions in the research window.
     * @nullable
     */
    after_converted: number | null
    /** Whether values are ratios, counts or values as measured by the insight. */
    unit: string
    /**
     * Fraction of the total change, for additive measures.
     * @nullable
     */
    contribution: number | null
    /**
     * Segment's change minus the change in its complement.
     * @nullable
     */
    gap: number | null
    /**
     * Complement value minus segment value in the latest period.
     * @nullable
     */
    level_gap: number | null
    /**
     * Additional conversions if the segment reached the complement rate, when the counts form a partition.
     * @nullable
     */
    level_gain: number | null
}

export interface HogPendingGoalResearchApi {
    /** Stable trigger ID. */
    id: string
    /** Goal being researched. */
    goal_id: string
    /** Goal revision used for the comparison. */
    goal_revision: number
    /** Trend episode that triggered research. */
    episode: string
    /** Reason research is due.
     *
     * * `recover` - Recover
     * * `explain` - Explain
     * * `opportunity` - Opportunity
     * * `measure` - Measure */
    mode: HogGoalResearchModeEnumApi
    /** Research status.
     *
     * * `pending` - Pending
     * * `submitted` - Submitted
     * * `no_finding` - No finding
     * * `failed` - Failed
     * * `stopped` - Stopped
     * * `record_refused` - Record refused */
    status: HogGoalResearchStatusEnumApi
    /**
     * Number of research attempts.
     * @minimum 0
     */
    attempts?: number
    /** Original trigger for a follow-up round. */
    root_trigger_id?: string
    /**
     * Follow-up round.
     * @minimum 1
     * @maximum 2
     */
    round?: number
    /** Earliest a later daily check can retry. */
    retry_at?: string
    /**
     * Why research is waiting or closed.
     * @nullable
     */
    reason?: string | null
    /** Completed proposal that is being measured. */
    proposal_id?: string
    /** Frozen measurement windows. */
    comparison: HogGoalComparisonApi
    /** Frozen exact measurements by segment. */
    segments: HogGoalSegmentApi[]
}

export interface HogNeedApi {
    /** Card ID shared by the main timeline and Needs you. */
    id: string
    /** Kind of question or decision, such as approval for a task waiting to start. */
    kind: string
    /** Question shown in chat. Task and goal research questions are capped at 200 characters. */
    question: string
    /** Optional Markdown with what the task or Scout checked. */
    details?: string
    /** Current status of the card.
     *
     * * `open` - Open
     * * `resolved` - Resolved
     * * `closed` - Closed */
    status: HogNeedStatusEnumApi
    /** ID of the work that produced the card. */
    source: string
    /** When the card appeared. */
    opened_at: string
    /** Choices and inputs accepted for this request. */
    options: HogNeedOptionApi[]
    /** The recorded choice and what happened. */
    resolution?: HogNeedResolutionApi
    /** The final state of the request. */
    closure?: HogNeedClosureApi
}

export type HogPendingQuestionApiSuggestionsItem =
    | 'AnswerInChat'
    | 'Investigate'
    | 'Leave'
    | {
          SortAgain?: {
              message: string
          }
          DraftReply?: {
              draft: string
              task_title: string
          }
          MakeTask?: {
              title: string
          }
          GoalProposal?: string
          AcceptEvidence?: {
              message: string
              task?: string | null
              fact?: string | null
          }
          LinkRepository?: {
              repository: string
              previous?: string | null
          }
          ChooseFileRevision?: {
              path: string
              current: number
              candidate: number
              use_candidate: boolean
          }
          ResolveFacts?: {
              changed: string
              other: string
              resolution: 'KeepChanged' | 'KeepExisting' | 'KeepBoth' | 'KeepDependent' | 'RetireDependent'
          }
      }

export interface HogPendingQuestionApi {
    /** Short summary of the question. */
    summary: string
    /** Why the agent asks. */
    reason: string
    /** Choices offered to the person. */
    suggestions: HogPendingQuestionApiSuggestionsItem[]
}

export interface HogReportVerdictApi {
    /** 'Resolved' or 'Dismissed'. */
    outcome: string
    /** Why the report was closed. */
    reason: string
}

export interface HogReportExternalApi {
    /** Report ID in its provider. */
    id: string
    /** Link to the report. */
    url?: string
}

export interface HogReportSourcesApi {
    /** IDs of messages the report cites. */
    references: string[]
    /** How the person closed the report. */
    verdict?: HogReportVerdictApi
    /** Report in an external system. */
    external?: HogReportExternalApi | null
    /** Report priority, such as 'P1'. Only older reports carry it. Lower sorts first. */
    priority?: string
}

export interface HogMessageOriginApi {
    /** Connection the message came from, such as 'user'. */
    connection: string
    /** Channel in the connection. */
    channel: string
    /** Display name of the author. */
    author: string
    /** When the message was sent. */
    at: string
}

/**
 * What produced the message, such as 'User', 'System' or a routine.
 */
export type HogMessageApiProducer = string | { [key: string]: unknown }

export interface HogMessageApi {
    /** Message ID. */
    id: string
    /** What produced the message, such as 'User', 'System' or a routine. */
    producer: HogMessageApiProducer
    /** External origin of the message, if any. */
    origin: HogMessageOriginApi | null
    /** Display name of the author. */
    author: string
    /** When the message arrived. */
    at: string
    /** Message text, in Markdown. */
    text: string
}

/**
 * Thread state: 'Sorting', 'Handled', NeedsYou with a question, or Skipped.
 */
export type HogThreadApiState =
    | string
    | {
          NeedsYou?: {
              reason: string
              suggestions: (
                  | 'AnswerInChat'
                  | 'Investigate'
                  | 'Leave'
                  | {
                        SortAgain?: {
                            message: string
                        }
                        DraftReply?: {
                            draft: string
                            task_title: string
                        }
                        MakeTask?: {
                            title: string
                        }
                        GoalProposal?: string
                        AcceptEvidence?: {
                            message: string
                            task?: string | null
                            fact?: string | null
                        }
                        LinkRepository?: {
                            repository: string
                            previous?: string | null
                        }
                        ChooseFileRevision?: {
                            path: string
                            current: number
                            candidate: number
                            use_candidate: boolean
                        }
                        ResolveFacts?: {
                            changed: string
                            other: string
                            resolution:
                                | 'KeepChanged'
                                | 'KeepExisting'
                                | 'KeepBoth'
                                | 'KeepDependent'
                                | 'RetireDependent'
                        }
                    }
              )[]
          }
          Skipped?: {
              reason?: string
              rule?: string | null
          }
      }

export type HogThreadApiOutcomesItem =
    | string
    | {
          Reply?: {
              to: string | { [key: string]: unknown }
              text: string
              at?: string
              run?: string
              system?: boolean
              change?: {
                  id: string
                  kind: 'mission_set'
                  mission: string
              }
              /**
               * Visible tool steps in this run. Zero means no steps. Absent when the count is unavailable.
               * @minimum 0
               */
              steps_count?: number
              /**
               * Elapsed seconds from run creation to completion or stop, rounded to the nearest second.
               * @minimum 0
               */
              work_duration_seconds?: number
          }
          Task?: string
          Fact?: string
      }

export interface HogThreadApi {
    /** Thread ID. For a chat thread, the ID of its first message. */
    id: string
    /** Thread key. A file review uses 'file-review/<revision>/<path>'. */
    key: string
    /** First line of the thread. */
    subject: string
    /** Current summary of the thread. */
    summary: string
    /** Thread state: 'Sorting', 'Handled', NeedsYou with a question, or Skipped. */
    state: HogThreadApiState
    /** The request for a person shown in the main timeline. */
    need?: HogNeedApi
    /** Version of the open question. Commands send it back. */
    review_version: number
    /**
     * Task that started the thread.
     * @nullable
     */
    parent_task?: string | null
    /** Questions that wait behind the open one. */
    pending_questions?: HogPendingQuestionApi[]
    /** Report details, for an agent report. */
    report_sources?: HogReportSourcesApi
    /** Messages in the thread, oldest first. */
    messages: HogMessageApi[]
    /** Replies, tasks and facts that came from it. */
    outcomes: HogThreadApiOutcomesItem[]
    /** Whether the thread changed since the person opened it. */
    unseen: boolean
    /** When the thread started. */
    created_at: string
    /** When the thread last changed. */
    updated_at: string
}

export interface HogTaskActionApi {
    /** Kind of action that needs approval, such as 'send-email'. */
    kind: string
    /** What the agent asks to do. */
    label: string
}

export interface HogTaskLogEntryApi {
    /** When the entry was written. */
    at: string
    /** What happened. */
    text: string
}

/**
 * Who added the task: 'User', 'Agent', or a Routine with its ID.
 */
export type HogTaskApiAddedBy = string | { [key: string]: unknown }

/**
 * Who does the task, such as 'ChatAnswer', 'Human' or a Routine with its ID.
 */
export type HogTaskApiAssignment = string | { [key: string]: unknown } | null

export interface HogTaskApi {
    /** Goal proposal approved to start this task. */
    proposal_id?: string
    /** Task ID. */
    id: string
    /** Task title. */
    title: string
    /** Board column of the task.
     *
     * * `Todo` - To do
     * * `InProgress` - In progress
     * * `NeedsYou` - Needs you
     * * `Done` - Done */
    column: HogTaskColumnEnumApi
    /** Who added the task: 'User', 'Agent', or a Routine with its ID. */
    added_by: HogTaskApiAddedBy
    /** Who does the task, such as 'ChatAnswer', 'Human' or a Routine with its ID. */
    assignment?: HogTaskApiAssignment
    /**
     * Thread that started the task.
     * @nullable
     */
    from_thread: string | null
    /**
     * Parent task, for a subtask.
     * @nullable
     */
    parent?: string | null
    /** Whether the task waits to start. */
    queued: boolean
    /** Whether the task waits for approval before it starts. */
    review_before_start: boolean
    /** Whether the budget stopped this task from starting. */
    budget_blocked?: boolean
    /** Version of the open review. Commands send it back. */
    review_version: number
    /**
     * Current worker status text, such as 'Revising'.
     * @nullable
     */
    worker: string | null
    /** Action that waits for approval, if any. */
    action: HogTaskActionApi | null
    /** Brief the agent works from. */
    instructions?: string
    /**
     * Question the agent asks the person.
     * @nullable
     */
    input_question?: string | null
    /**
     * Result text, in Markdown.
     * @nullable
     */
    result: string | null
    /**
     * Draft reply for the person to check.
     * @nullable
     */
    draft: string | null
    /** Model the task runs with. */
    model?: string
    /** Task history, oldest first. */
    log: HogTaskLogEntryApi[]
    /** When the task was added. */
    created_at: string
    /** When the task last changed. */
    updated_at: string
}

export type HogActivityApiChangeKind = (typeof HogActivityApiChangeKind)[keyof typeof HogActivityApiChangeKind]

export const HogActivityApiChangeKind = {
    MissionSet: 'mission_set',
} as const

/**
 * Who did it: 'User', 'Agent', or an Inbox thread.
 */
export type HogActivityApiActor = string | { [key: string]: unknown }

/**
 * What changed: 'Topic', or a Task, Thread, Fact or Rule with its ID.
 */
export type HogActivityApiSubject =
    | string
    | {
          Task?: string
          Thread?: string
          Fact?: string
          Rule?: string
          Goal?: string
      }

/**
 * Identity and value of a mission change.
 */
export type HogActivityApiChange = {
    id: string
    kind: HogActivityApiChangeKind
    mission: string
}

export interface HogActivityApi {
    /** When it happened. */
    at: string
    /** Who did it: 'User', 'Agent', or an Inbox thread. */
    actor: HogActivityApiActor
    /** What changed: 'Topic', or a Task, Thread, Fact or Rule with its ID. */
    subject: HogActivityApiSubject
    /** What happened. */
    text: string
    /** Identity and value of a mission change. */
    change?: HogActivityApiChange
}

/**
 * The change, such as TaskMoved or FactRemoved with its details.
 */
export type HogHistoryEntryApiKind =
    | string
    | {
          TaskAdded?: string
          TaskUpdated?: string
          TaskMoved?: {
              task: string
              from: string
              to: string
          }
          TaskApproved?: {
              task: string
              offer_always: boolean
          }
          FactAdded?: string
          FactRemoved?: string
          /**
           * @minItems 2
           * @maxItems 2
           */
          FactSuperseded?: string[]
          /**
           * @minItems 2
           * @maxItems 2
           */
          FactInvalidated?: string[]
          GoalAdded?: string
          RuleAdded?: string
          RuleRemoved?: string
          ThreadOpened?: string
          ThreadUpdated?: string
          ThreadSkipped?: string
          /**
           * @minItems 2
           * @maxItems 2
           */
          MessageReceived?: string[]
          TopicUpdated?: string
      }

export interface HogHistoryEntryApi {
    /** When the change happened. */
    at: string
    /** The change, such as TaskMoved or FactRemoved with its details. */
    kind: HogHistoryEntryApiKind
}

/**
 * Findings by trigger ID.
 */
export type HogTopicStateApiGoalFindings = { [key: string]: HogGoalFindingApi }

/**
 * Proposals by ID.
 */
export type HogTopicStateApiGoalProposals = { [key: string]: HogGoalProposalApi }

/**
 * Goal Scout runs by trigger ID.
 */
export type HogTopicStateApiGoalScoutRuns = { [key: string]: HogGoalScoutRunApi }

/**
 * Deleted file paths, with the revision at deletion.
 */
export type HogTopicStateApiDeletedFiles = { [key: string]: number }

/**
 * Removed facts, by ID.
 */
export type HogTopicStateApiRemovedFacts = { [key: string]: HogFactApi }

/**
 * Removed rules, by ID: [removed at, position, rule].
 */
export type HogTopicStateApiRemovedRules = { [key: string]: [string, number, HogRuleApi] }

export interface HogTopicStateApi {
    /** Permissions grouped for display. */
    permissions: HogPermissionGroupApi[]
    /** Requests waiting for the person, in queue order. */
    open_requests: HogOpenRequestApi[]
    /** Name, mission and knowledge of the Hog. */
    topic: HogTopicApi
    /** Findings by trigger ID. */
    goal_findings: HogTopicStateApiGoalFindings
    /** Proposals by ID. */
    goal_proposals: HogTopicStateApiGoalProposals
    /** Goal Scout runs by trigger ID. */
    goal_scout_runs: HogTopicStateApiGoalScoutRuns
    /** Goal research due to start. */
    pending_goal_research: HogPendingGoalResearchApi[]
    /** Whether the Hog is archived. */
    archived: boolean
    /** Whether the Hog is deleted. */
    deleted: boolean
    /** IDs of archived threads. */
    archived_threads: string[]
    /** Deleted file paths, with the revision at deletion. */
    deleted_files: HogTopicStateApiDeletedFiles
    /** Removed facts, by ID. */
    removed_facts: HogTopicStateApiRemovedFacts
    /** Removed rules, by ID: [removed at, position, rule]. */
    removed_rules: HogTopicStateApiRemovedRules
    /** Chat threads, inbox items and agent reports. */
    threads: HogThreadApi[]
    /** Tasks on the board, including chat answer tasks. */
    tasks: HogTaskApi[]
    /** Activity log, oldest first. */
    activity: HogActivityApi[]
    /** Change history, oldest first. */
    history: HogHistoryEntryApi[]
    /** Linked scouts, when the Hog has any. */
    scouts?: HogScoutApi[]
}

export interface HogLiveApi {
    /** Chat threads with a running reply. */
    threads: string[]
    /** Tasks with a running run. */
    tasks: string[]
    /** Running Scout IDs. */
    scouts?: string[]
}

export interface HogChatItemKeyApi {
    /**
     * Chat thread ID. Null for a standalone routine row.
     * @nullable
     */
    thread_id: string | null
    /** Message, reply, status or routine key as displayed in chat. */
    item_id: string
}

export interface HogSnapshotApi {
    /** Revision of the Hog. A higher revision is newer. */
    revision: number
    /** Full state of the Hog. */
    state: HogTopicStateApi
    /** Replies, tasks and Scouts running now. */
    live: HogLiveApi
    /** First chat item from someone other than you since your last visit. */
    first_unseen: HogChatItemKeyApi | null
}

export interface HogChangesApi {
    /** Hogs that changed after the cursor, at their latest revision. */
    topics: HogSnapshotApi[]
    /** Cursor for the next request. */
    cursor: number
    /** Whether more changes wait. Request again with the new cursor. */
    more: boolean
    /** Current Scout run IDs by Hog ID, independent of the change cursor. */
    live_scouts?: HogChangesApiLiveScouts
}

/**
 * Command kind.
 */
export type HogCreateTopicCommandApiKind =
    (typeof HogCreateTopicCommandApiKind)[keyof typeof HogCreateTopicCommandApiKind]

export const HogCreateTopicCommandApiKind = {
    CreateTopic: 'CreateTopic',
} as const

/**
 * Create the Hog and send an optional first chat message.
 */
export interface HogCreateTopicCommandApi {
    /** Hog name. */
    name: string
    /** First chat message. An ongoing mission can be saved from chat. */
    mission: string
    /**
     * Weekly limit of at least $1. Null means no limit.
     * @minimum 1
     * @nullable
     */
    weekly_usd?: number | null
    /** Command kind. */
    kind: HogCreateTopicCommandApiKind
}

/**
 * Command kind.
 */
export type HogCreateTopicWithoutSortCommandApiKind =
    (typeof HogCreateTopicWithoutSortCommandApiKind)[keyof typeof HogCreateTopicWithoutSortCommandApiKind]

export const HogCreateTopicWithoutSortCommandApiKind = {
    CreateTopicWithoutSort: 'CreateTopicWithoutSort',
} as const

/**
 * Create the Hog without starting a conversation.
 */
export interface HogCreateTopicWithoutSortCommandApi {
    /** Hog name. */
    name: string
    /** The draft first message. Send it separately with a Chat command. */
    mission: string
    /**
     * Weekly limit of at least $1. Null means no limit.
     * @minimum 1
     * @nullable
     */
    weekly_usd?: number | null
    /** Command kind. */
    kind: HogCreateTopicWithoutSortCommandApiKind
}

/**
 * Command kind.
 */
export type HogArchiveTopicCommandApiKind =
    (typeof HogArchiveTopicCommandApiKind)[keyof typeof HogArchiveTopicCommandApiKind]

export const HogArchiveTopicCommandApiKind = {
    ArchiveTopic: 'ArchiveTopic',
} as const

/**
 * Archive the Hog and stop its work.
 */
export interface HogArchiveTopicCommandApi {
    /** Command kind. */
    kind: HogArchiveTopicCommandApiKind
}

/**
 * Command kind.
 */
export type HogUnarchiveTopicCommandApiKind =
    (typeof HogUnarchiveTopicCommandApiKind)[keyof typeof HogUnarchiveTopicCommandApiKind]

export const HogUnarchiveTopicCommandApiKind = {
    UnarchiveTopic: 'UnarchiveTopic',
} as const

/**
 * Restore an archived Hog.
 */
export interface HogUnarchiveTopicCommandApi {
    /** Command kind. */
    kind: HogUnarchiveTopicCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeleteTopicCommandApiKind =
    (typeof HogDeleteTopicCommandApiKind)[keyof typeof HogDeleteTopicCommandApiKind]

export const HogDeleteTopicCommandApiKind = {
    DeleteTopic: 'DeleteTopic',
} as const

/**
 * Delete the Hog and stop its work.
 */
export interface HogDeleteTopicCommandApi {
    /** Command kind. */
    kind: HogDeleteTopicCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeleteTaskCommandApiKind = (typeof HogDeleteTaskCommandApiKind)[keyof typeof HogDeleteTaskCommandApiKind]

export const HogDeleteTaskCommandApiKind = {
    DeleteTask: 'DeleteTask',
} as const

/**
 * Delete a task.
 */
export interface HogDeleteTaskCommandApi {
    /** Task to delete. */
    task: string
    /** Command kind. */
    kind: HogDeleteTaskCommandApiKind
}

/**
 * Command kind.
 */
export type HogArchiveThreadCommandApiKind =
    (typeof HogArchiveThreadCommandApiKind)[keyof typeof HogArchiveThreadCommandApiKind]

export const HogArchiveThreadCommandApiKind = {
    ArchiveThread: 'ArchiveThread',
} as const

/**
 * Archive an inbox item.
 */
export interface HogArchiveThreadCommandApi {
    /** Thread to archive. */
    thread: string
    /** Command kind. */
    kind: HogArchiveThreadCommandApiKind
}

/**
 * Command kind.
 */
export type HogMarkVisitedCommandApiKind =
    (typeof HogMarkVisitedCommandApiKind)[keyof typeof HogMarkVisitedCommandApiKind]

export const HogMarkVisitedCommandApiKind = {
    MarkVisited: 'MarkVisited',
} as const

/**
 * Record the current server time as your visit to this Hog.
 */
export interface HogMarkVisitedCommandApi {
    /** Command kind. */
    kind: HogMarkVisitedCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeleteFileCommandApiKind = (typeof HogDeleteFileCommandApiKind)[keyof typeof HogDeleteFileCommandApiKind]

export const HogDeleteFileCommandApiKind = {
    DeleteFile: 'DeleteFile',
} as const

/**
 * Delete a file.
 */
export interface HogDeleteFileCommandApi {
    /** Path of the file. */
    path: string
    /** Command kind. */
    kind: HogDeleteFileCommandApiKind
}

/**
 * Command kind.
 */
export type HogRestoreRuleCommandApiKind =
    (typeof HogRestoreRuleCommandApiKind)[keyof typeof HogRestoreRuleCommandApiKind]

export const HogRestoreRuleCommandApiKind = {
    RestoreRule: 'RestoreRule',
} as const

/**
 * Restore a removed rule.
 */
export interface HogRestoreRuleCommandApi {
    /** Rule to restore. */
    rule: string
    /** Command kind. */
    kind: HogRestoreRuleCommandApiKind
}

/**
 * * `Resolved` - Resolved
 * * `Dismissed` - Dismissed
 */
export type HogSetReportVerdictCommandOutcomeEnumApi =
    (typeof HogSetReportVerdictCommandOutcomeEnumApi)[keyof typeof HogSetReportVerdictCommandOutcomeEnumApi]

export const HogSetReportVerdictCommandOutcomeEnumApi = {
    Resolved: 'Resolved',
    Dismissed: 'Dismissed',
} as const

/**
 * Command kind.
 */
export type HogSetReportVerdictCommandApiKind =
    (typeof HogSetReportVerdictCommandApiKind)[keyof typeof HogSetReportVerdictCommandApiKind]

export const HogSetReportVerdictCommandApiKind = {
    SetReportVerdict: 'SetReportVerdict',
} as const

/**
 * Resolve, dismiss or reopen an agent report.
 */
export interface HogSetReportVerdictCommandApi {
    /** Report thread. */
    thread: string
    /** Verdict, or null to reopen.
     *
     * * `Resolved` - Resolved
     * * `Dismissed` - Dismissed */
    outcome: HogSetReportVerdictCommandOutcomeEnumApi | null
    /** Why. */
    reason: string
    /** Command kind. */
    kind: HogSetReportVerdictCommandApiKind
}

/**
 * Command kind.
 */
export type HogAddConfiguredTaskCommandApiKind =
    (typeof HogAddConfiguredTaskCommandApiKind)[keyof typeof HogAddConfiguredTaskCommandApiKind]

export const HogAddConfiguredTaskCommandApiKind = {
    AddConfiguredTask: 'AddConfiguredTask',
} as const

/**
 * Add a task, and start it unless start is false.
 */
export interface HogAddConfiguredTaskCommandApi {
    /** Start the task now. */
    start?: boolean
    /** Task ID. Generate a new one. */
    id: string
    /** Task title. */
    title: string
    /**
     * Model for the task.
     * @nullable
     */
    model?: string | null
    /**
     * Reasoning effort for the task.
     * @nullable
     */
    reasoning_effort?: string | null
    /**
     * Brief for the agent.
     * @nullable
     */
    instructions?: string | null
    /**
     * Billing for the task.
     * @nullable
     */
    billing?: string | null
    /** Let the agent name the task. */
    untitled?: boolean
    /** Whether the agent added the task. */
    by_agent?: boolean
    /** Command kind. */
    kind: HogAddConfiguredTaskCommandApiKind
}

/**
 * Command kind.
 */
export type HogAnswerCommandApiKind = (typeof HogAnswerCommandApiKind)[keyof typeof HogAnswerCommandApiKind]

export const HogAnswerCommandApiKind = {
    Answer: 'Answer',
} as const

/**
 * The chosen suggestion.
 */
export type HogAnswerCommandApiSuggestion =
    | 'AnswerInChat'
    | 'Investigate'
    | 'Leave'
    | {
          SortAgain?: {
              message: string
          }
          DraftReply?: {
              draft: string
              task_title: string
          }
          MakeTask?: {
              title: string
          }
          GoalProposal?: string
          AcceptEvidence?: {
              message: string
              task?: string | null
              fact?: string | null
          }
          LinkRepository?: {
              repository: string
              previous?: string | null
          }
          ChooseFileRevision?: {
              path: string
              current: number
              candidate: number
              use_candidate: boolean
          }
          ResolveFacts?: {
              changed: string
              other: string
              resolution: 'KeepChanged' | 'KeepExisting' | 'KeepBoth' | 'KeepDependent' | 'RetireDependent'
          }
      }

/**
 * Answer an open question with one of its suggestions.
 */
export interface HogAnswerCommandApi {
    /** Thread with the question. */
    thread: string
    /**
     * Review version from the thread.
     * @minimum 0
     * @nullable
     */
    expected_review?: number | null
    /** The chosen suggestion. */
    suggestion: HogAnswerCommandApiSuggestion
    /** ID for a task the answer may create. Generate a new one. */
    task_id: string
    /** Command kind. */
    kind: HogAnswerCommandApiKind
}

/**
 * Command kind.
 */
export type HogApproveCommandApiKind = (typeof HogApproveCommandApiKind)[keyof typeof HogApproveCommandApiKind]

export const HogApproveCommandApiKind = {
    Approve: 'Approve',
} as const

/**
 * Approve the action a task waits on.
 */
export interface HogApproveCommandApi {
    /** Task to approve. */
    task: string
    /**
     * Review version from the task. A stale version is rejected.
     * @minimum 0
     * @nullable
     */
    expected_review?: number | null
    /**
     * Edited draft to send instead of the agent's draft.
     * @nullable
     */
    edited_draft?: string | null
    /** Also add a rule that allows this kind of action. */
    always: boolean
    /** ID for the permission set by Always allow. Generate a new one. */
    rule_id: string
    /** Command kind. */
    kind: HogApproveCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeclineFollowUpCommandApiKind =
    (typeof HogDeclineFollowUpCommandApiKind)[keyof typeof HogDeclineFollowUpCommandApiKind]

export const HogDeclineFollowUpCommandApiKind = {
    DeclineFollowUp: 'DeclineFollowUp',
} as const

/**
 * Decline a follow-up task.
 */
export interface HogDeclineFollowUpCommandApi {
    /** Task to decline. */
    task: string
    /**
     * Review version from the task.
     * @minimum 0
     */
    expected_review: number
    /** Command kind. */
    kind: HogDeclineFollowUpCommandApiKind
}

/**
 * Command kind.
 */
export type HogSendBackCommandApiKind = (typeof HogSendBackCommandApiKind)[keyof typeof HogSendBackCommandApiKind]

export const HogSendBackCommandApiKind = {
    SendBack: 'SendBack',
} as const

/**
 * Send a task back to the agent with a note.
 */
export interface HogSendBackCommandApi {
    /** Task to send back. */
    task: string
    /**
     * Review version from the task. A stale version is rejected.
     * @minimum 0
     * @nullable
     */
    expected_review?: number | null
    /** What to change. */
    note: string
    /** Command kind. */
    kind: HogSendBackCommandApiKind
}

/**
 * Command kind.
 */
export type HogCancelRunCommandApiKind = (typeof HogCancelRunCommandApiKind)[keyof typeof HogCancelRunCommandApiKind]

export const HogCancelRunCommandApiKind = {
    CancelRun: 'CancelRun',
} as const

/**
 * Stop the run of a task.
 */
export interface HogCancelRunCommandApi {
    /** Task to stop. */
    task: string
    /** Command kind. */
    kind: HogCancelRunCommandApiKind
}

/**
 * Command kind.
 */
export type HogMoveTaskCommandApiKind = (typeof HogMoveTaskCommandApiKind)[keyof typeof HogMoveTaskCommandApiKind]

export const HogMoveTaskCommandApiKind = {
    MoveTask: 'MoveTask',
} as const

/**
 * Move a task to another column.
 */
export interface HogMoveTaskCommandApi {
    /** Task to move. */
    task: string
    /** Target column.
     *
     * * `Todo` - To do
     * * `InProgress` - In progress
     * * `NeedsYou` - Needs you
     * * `Done` - Done */
    column: HogTaskColumnEnumApi
    /** Command kind. */
    kind: HogMoveTaskCommandApiKind
}

/**
 * Command kind.
 */
export type HogStartTaskCommandApiKind = (typeof HogStartTaskCommandApiKind)[keyof typeof HogStartTaskCommandApiKind]

export const HogStartTaskCommandApiKind = {
    StartTask: 'StartTask',
} as const

/**
 * Start a queued task.
 */
export interface HogStartTaskCommandApi {
    /** Task to start. */
    task: string
    /** Command kind. */
    kind: HogStartTaskCommandApiKind
}

/**
 * Command kind.
 */
export type HogStartTaskWithInputCommandApiKind =
    (typeof HogStartTaskWithInputCommandApiKind)[keyof typeof HogStartTaskWithInputCommandApiKind]

export const HogStartTaskWithInputCommandApiKind = {
    StartTaskWithInput: 'StartTaskWithInput',
} as const

/**
 * Start a task with extra input from the person.
 */
export interface HogStartTaskWithInputCommandApi {
    /** Task to start. */
    task: string
    /** Input for the agent. */
    message: string
    /**
     * Model for the run.
     * @nullable
     */
    model?: string | null
    /** Command kind. */
    kind: HogStartTaskWithInputCommandApiKind
}

/**
 * Command kind.
 */
export type HogAddGoalCommandApiKind = (typeof HogAddGoalCommandApiKind)[keyof typeof HogAddGoalCommandApiKind]

export const HogAddGoalCommandApiKind = {
    AddGoal: 'AddGoal',
} as const

/**
 * Add a goal measured by a saved insight.
 */
export interface HogAddGoalCommandApi {
    /**
     * One clause describing the goal, without numbers.
     * @maxLength 90
     */
    text: string
    /** Primary or secondary goal.
     *
     * * `primary` - Primary
     * * `secondary` - Secondary */
    role: HogGoalRoleEnumApi
    /** Which direction is better.
     *
     * * `up` - Higher is better
     * * `down` - Lower is better */
    better_when: HogGoalDirectionEnumApi
    /**
     * Short ID of a saved insight in the project.
     * @maxLength 12
     */
    insight_short_id: string
    /** Period requested by the person.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    period?: CalendarUnitEnumApi | null
    /** Command kind. */
    kind: HogAddGoalCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetGoalInsightCommandApiKind =
    (typeof HogSetGoalInsightCommandApiKind)[keyof typeof HogSetGoalInsightCommandApiKind]

export const HogSetGoalInsightCommandApiKind = {
    SetGoalInsight: 'SetGoalInsight',
} as const

/**
 * Link a saved insight to an existing goal.
 */
export interface HogSetGoalInsightCommandApi {
    /** Goal ID. */
    goal: string
    /**
     * Short ID of a saved insight in the project.
     * @maxLength 12
     */
    insight_short_id: string
    /** Command kind. */
    kind: HogSetGoalInsightCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetGoalDirectionCommandApiKind =
    (typeof HogSetGoalDirectionCommandApiKind)[keyof typeof HogSetGoalDirectionCommandApiKind]

export const HogSetGoalDirectionCommandApiKind = {
    SetGoalDirection: 'SetGoalDirection',
} as const

/**
 * Choose what counts as an improvement for a goal.
 */
export interface HogSetGoalDirectionCommandApi {
    /** Goal ID. */
    goal: string
    better_when: HogGoalDirectionEnumApi
    /** Command kind. */
    kind: HogSetGoalDirectionCommandApiKind
}

/**
 * Command kind.
 */
export type HogApproveProposalCommandApiKind =
    (typeof HogApproveProposalCommandApiKind)[keyof typeof HogApproveProposalCommandApiKind]

export const HogApproveProposalCommandApiKind = {
    ApproveProposal: 'ApproveProposal',
} as const

/**
 * Approve a proposal and start its task.
 */
export interface HogApproveProposalCommandApi {
    /** Proposal ID. */
    proposal: string
    /** Command kind. */
    kind: HogApproveProposalCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeclineProposalCommandApiKind =
    (typeof HogDeclineProposalCommandApiKind)[keyof typeof HogDeclineProposalCommandApiKind]

export const HogDeclineProposalCommandApiKind = {
    DeclineProposal: 'DeclineProposal',
} as const

/**
 * Decline a proposal.
 */
export interface HogDeclineProposalCommandApi {
    /** Proposal ID. */
    proposal: string
    /** Command kind. */
    kind: HogDeclineProposalCommandApiKind
}

/**
 * Command kind.
 */
export type HogSetPostHogChangesCommandApiKind =
    (typeof HogSetPostHogChangesCommandApiKind)[keyof typeof HogSetPostHogChangesCommandApiKind]

export const HogSetPostHogChangesCommandApiKind = {
    SetPostHogChanges: 'SetPostHogChanges',
} as const

/**
 * Choose when the Hog must ask about PostHog changes.
 */
export interface HogSetPostHogChangesCommandApi {
    /** The PostHog changes setting.
     *
     * * `ask_first` - ask_first
     * * `allow_all` - allow_all */
    posthog_changes: PosthogChangesEnumApi
    /** Command kind. */
    kind: HogSetPostHogChangesCommandApiKind
}

/**
 * Command kind.
 */
export type HogAddRuleCommandApiKind = (typeof HogAddRuleCommandApiKind)[keyof typeof HogAddRuleCommandApiKind]

export const HogAddRuleCommandApiKind = {
    AddRule: 'AddRule',
} as const

/**
 * Add a rule.
 */
export interface HogAddRuleCommandApi {
    /** The rule. */
    rule: HogRuleApi
    /** Command kind. */
    kind: HogAddRuleCommandApiKind
}

/**
 * Command kind.
 */
export type HogRemoveRuleCommandApiKind = (typeof HogRemoveRuleCommandApiKind)[keyof typeof HogRemoveRuleCommandApiKind]

export const HogRemoveRuleCommandApiKind = {
    RemoveRule: 'RemoveRule',
} as const

/**
 * Remove a rule.
 */
export interface HogRemoveRuleCommandApi {
    /** Rule to remove. */
    rule: string
    /** Command kind. */
    kind: HogRemoveRuleCommandApiKind
}

export interface HogSourceLinkApi {
    /** Source link ID. Generate a new one. */
    id: string
    /** Connection that owns the source, such as 'posthog' or 'github'. */
    connection: string
    /** Kind of source, such as 'dashboard' or 'repository'. */
    kind: string
    /** Identifier of the source in its connection. */
    key: string
    /** Display name of the source. */
    label: string
}

/**
 * Command kind.
 */
export type HogAddContextSourceCommandApiKind =
    (typeof HogAddContextSourceCommandApiKind)[keyof typeof HogAddContextSourceCommandApiKind]

export const HogAddContextSourceCommandApiKind = {
    AddContextSource: 'AddContextSource',
} as const

/**
 * Link a source.
 */
export interface HogAddContextSourceCommandApi {
    /** The source. */
    source: HogSourceLinkApi
    /** Whether the agent linked the source. */
    by_agent?: boolean
    /** Command kind. */
    kind: HogAddContextSourceCommandApiKind
}

/**
 * Command kind.
 */
export type HogReceiveReportCommandApiKind =
    (typeof HogReceiveReportCommandApiKind)[keyof typeof HogReceiveReportCommandApiKind]

export const HogReceiveReportCommandApiKind = {
    ReceiveReport: 'ReceiveReport',
} as const

/**
 * File a report in the inbox.
 */
export interface HogReceiveReportCommandApi {
    /** Thread ID for the report. */
    thread: string
    /** Message ID for the report. */
    message: string
    /** Report ID in its provider. */
    report_id: string
    /** Report title. */
    title: string
    /** Report summary. */
    summary: string
    /** Link to the report. */
    url: string
    /** When the report was filed. */
    at: string
    /** Command kind. */
    kind: HogReceiveReportCommandApiKind
}

/**
 * Command kind.
 */
export type HogMarkSeenCommandApiKind = (typeof HogMarkSeenCommandApiKind)[keyof typeof HogMarkSeenCommandApiKind]

export const HogMarkSeenCommandApiKind = {
    MarkSeen: 'MarkSeen',
} as const

/**
 * Mark a thread as seen.
 */
export interface HogMarkSeenCommandApi {
    /** Thread to mark. */
    thread: string
    /** Command kind. */
    kind: HogMarkSeenCommandApiKind
}

/**
 * Command kind.
 */
export type HogAddFactCommandApiKind = (typeof HogAddFactCommandApiKind)[keyof typeof HogAddFactCommandApiKind]

export const HogAddFactCommandApiKind = {
    AddFact: 'AddFact',
} as const

/**
 * Add a fact.
 */
export interface HogAddFactCommandApi {
    /** The fact. */
    fact: HogFactApi
    /** Command kind. */
    kind: HogAddFactCommandApiKind
}

/**
 * Command kind.
 */
export type HogChatCommandApiKind = (typeof HogChatCommandApiKind)[keyof typeof HogChatCommandApiKind]

export const HogChatCommandApiKind = {
    Chat: 'Chat',
} as const

/**
 * Send a chat message.
 */
export interface HogChatCommandApi {
    /** Message ID. Generate a new one. */
    message_id: string
    /** Message text, from 1 to 32000 characters. */
    text: string
    /** ID for the chat answer task. Generate a new one. */
    task_id: string
    /** Queue the message behind the running reply. */
    queue?: boolean
    /** Reply to this card directly without a model turn. */
    need_id?: string
    /** Command kind. */
    kind: HogChatCommandApiKind
}

/**
 * Command kind.
 */
export type HogResolveNeedCommandApiKind =
    (typeof HogResolveNeedCommandApiKind)[keyof typeof HogResolveNeedCommandApiKind]

export const HogResolveNeedCommandApiKind = {
    ResolveNeed: 'ResolveNeed',
} as const

/**
 * Answer an item in the main chat timeline.
 */
export interface HogResolveNeedCommandApi {
    /** Card ID. */
    need_id: string
    /** ID of the selected option. */
    option: string
    /**
     * Answer, note, edited draft, or repository name.
     * @maxLength 32000
     */
    text?: string
    /** Available model selected for a retry. */
    model?: string
    /** New weekly budget, where the choice asks for it. */
    weekly_usd?: number
    /** Command kind. */
    kind: HogResolveNeedCommandApiKind
}

/**
 * Command kind.
 */
export type HogDeferNeedCommandApiKind = (typeof HogDeferNeedCommandApiKind)[keyof typeof HogDeferNeedCommandApiKind]

export const HogDeferNeedCommandApiKind = {
    DeferNeed: 'DeferNeed',
} as const

/**
 * Move an open request to the end of the queue.
 */
export interface HogDeferNeedCommandApi {
    /** Card ID. */
    need_id: string
    /** Command kind. */
    kind: HogDeferNeedCommandApiKind
}

/**
 * Command kind.
 */
export type HogStopWorkCommandApiKind = (typeof HogStopWorkCommandApiKind)[keyof typeof HogStopWorkCommandApiKind]

export const HogStopWorkCommandApiKind = {
    StopWork: 'StopWork',
} as const

/**
 * Stop the current work or stop a specific board task.
 */
export interface HogStopWorkCommandApi {
    /** Task to stop, or omit to stop active work in the Hog. */
    task?: string
    /** Command kind. */
    kind: HogStopWorkCommandApiKind
}

export interface HogRoutineBindingApi {
    /** Routine ID. */
    id: string
    /** Display name of the routine. */
    name: string
    /** When the routine runs. */
    trigger: string
    /** System that runs the routine. Only 'posthog' is accepted. */
    backend: string
    /** ID of the routine in its backend. */
    external_id: string
    /** Whether the routine runs on its trigger. */
    enabled?: boolean
}

/**
 * Command kind.
 */
export type HogSetRoutineCommandApiKind = (typeof HogSetRoutineCommandApiKind)[keyof typeof HogSetRoutineCommandApiKind]

export const HogSetRoutineCommandApiKind = {
    SetRoutine: 'SetRoutine',
} as const

/**
 * Link or update a routine.
 */
export interface HogSetRoutineCommandApi {
    /** The routine. */
    routine: HogRoutineBindingApi
    /** Command kind. */
    kind: HogSetRoutineCommandApiKind
}

export type HogCommandApi =
    | HogCreateTopicCommandApi
    | HogCreateTopicWithoutSortCommandApi
    | HogRenameTopicCommandApi
    | HogSetTopicIconCommandApi
    | HogArchiveTopicCommandApi
    | HogUnarchiveTopicCommandApi
    | HogDeleteTopicCommandApi
    | HogDeleteTaskCommandApi
    | HogArchiveThreadCommandApi
    | HogMarkVisitedCommandApi
    | HogDeleteFileCommandApi
    | HogRestoreFactCommandApi
    | HogRestoreRuleCommandApi
    | HogSetReportVerdictCommandApi
    | HogAddConfiguredTaskCommandApi
    | HogAnswerCommandApi
    | HogApproveCommandApi
    | HogDeclineFollowUpCommandApi
    | HogSendBackCommandApi
    | HogCancelRunCommandApi
    | HogMoveTaskCommandApi
    | HogStartTaskCommandApi
    | HogStartTaskWithInputCommandApi
    | HogSetMissionCommandApi
    | HogAddGoalCommandApi
    | HogSetGoalInsightCommandApi
    | HogEditGoalCommandApi
    | HogDismissGoalRhythmCommandApi
    | HogSetGoalDirectionCommandApi
    | HogSetGoalRoleCommandApi
    | HogSetGoalRhythmCommandApi
    | HogApproveProposalCommandApi
    | HogDeclineProposalCommandApi
    | HogAcceptGoalBaselineCommandApi
    | HogRemoveGoalCommandApi
    | HogSetPermissionCommandApi
    | HogSetPostHogChangesCommandApi
    | HogSetBudgetCommandApi
    | HogAddRuleCommandApi
    | HogRemoveRuleCommandApi
    | HogAddContextSourceCommandApi
    | HogRemoveContextSourceCommandApi
    | HogReceiveReportCommandApi
    | HogMarkSeenCommandApi
    | HogAddFactCommandApi
    | HogRemoveFactCommandApi
    | HogChatCommandApi
    | HogResolveNeedCommandApi
    | HogDeferNeedCommandApi
    | HogStopWorkCommandApi
    | HogSetRoutineCommandApi

export interface HogCommandEnvelopeApi {
    /** Command ID. Reuse it when you retry the same command. */
    id: string
    /** Hog the command changes. */
    topic: string
    /** The change, tagged by kind. */
    command: HogCommandApi
    /** For a Chat command sent while the Hog is answering: deliver it to the running reply now instead of waiting for the reply to finish. */
    steer?: boolean
}

export interface HogCommandsRequestApi {
    /** Commands to apply, in order. */
    commands: HogCommandEnvelopeApi[]
}

export interface HogCommandsResponseApi {
    /** One receipt per command, in order. */
    results: HogCommandReceiptApi[]
}

export interface RoutineDetailsApi {
    /** Whether the person may run the routine now. */
    manual_run_allowed: boolean
    /** Whether the workflow runs on its trigger. */
    enabled: boolean
    /** When the workflow runs. */
    trigger: string
}

export interface SourceCandidateApi {
    /** Connection that owns the source. */
    connection: string
    /** Kind of source. */
    kind: string
    /** Identifier of the source in its connection. */
    key: string
    /** Display name of the source. */
    label: string
    /** Extra detail, such as a path. */
    detail: string
}

export interface SourceProviderApi {
    /** Integration ID. */
    id: number
    /** Integration kind: 'slack', 'linear', 'jira' or 'gitlab'. */
    provider: string
    /** Display name of the integration. */
    name: string
}

export interface SourceServerApi {
    /** Host of the connected app. */
    host: string
    /** Display name of the app. */
    name: string
    /** Connection kind. */
    connection: string
    /** Installation ID of the app. */
    installation_id: string
    /**
     * Search tool of the app, if any.
     * @nullable
     */
    tool: string | null
}

export interface ServerSearchApi {
    /** Search status: 'ok', 'no_search', 'unreadable', 'upstream_error', or the tool call status, such as 'needs_approval'. */
    status: string
    /** Why the search did not return items. */
    detail: string
    /**
     * Tool that ran the search, if any.
     * @nullable
     */
    tool: string | null
    /** Matching sources. */
    items: SourceCandidateApi[]
}

export interface HogArtifactApi {
    /** Task that produced the file. */
    task: string
    /** Run that produced the file. */
    run: string
    /** Artifact ID. */
    id: string
    /** File name. */
    name: string
    /** Artifact kind, such as 'output'. */
    kind: string
    /**
     * Size in bytes, if known.
     * @nullable
     */
    size: number | null
    /**
     * Media type, if known.
     * @nullable
     */
    content_type: string | null
    /**
     * When the file was uploaded, if known.
     * @nullable
     */
    updated_at: string | null
}

export interface HogBudgetApi {
    /** Measured spend this week in US dollars. */
    spent_usd: number
    /**
     * Weekly limit in US dollars, or null for no limit.
     * @nullable
     */
    limit_usd: number | null
    /** Whether all runs in this week are measured. */
    complete: boolean
    /** Whether all Scout costs for this Hog are known. */
    scout_cost_known: boolean
    /** Start of this week, Monday at 00:00 UTC. */
    week_start: string
    /** Start of next week, Monday at 00:00 UTC. */
    resets_at: string
}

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

export interface HogChatModelApi {
    /** Runtime that drives this model, such as 'claude' or 'codex'.
     *
     * * `claude` - claude
     * * `codex` - codex */
    runtime_adapter: RuntimeAdapterEnumApi
    /** Model ID. */
    model: string
    /** Display name of the model. */
    display_name: string
    /** Reasoning efforts the model accepts, in ascending order. */
    supported_efforts: ReasoningEffortEnumApi[]
    /**
     * Per-token cost against the baseline, such as '2.5x'.
     * @nullable
     */
    cost_multiplier?: string | null
    /** Largest context window, in tokens. */
    context_window?: number
    /** Whether the plan may run this model. */
    allowed?: boolean
}

/**
 * * `posthog-gateway` - PostHog credits
 * * `own-subscription` - Own subscription
 */
export type HogBillingEnumApi = (typeof HogBillingEnumApi)[keyof typeof HogBillingEnumApi]

export const HogBillingEnumApi = {
    PosthogGateway: 'posthog-gateway',
    OwnSubscription: 'own-subscription',
} as const

export interface HogChatModelsApi {
    /** Models the Hog chat may use. */
    models: HogChatModelApi[]
    /**
     * Chosen model, or null for the default.
     * @nullable
     */
    selected: string | null
    /**
     * Chosen reasoning effort, or null for the default.
     * @nullable
     */
    effort: string | null
    /**
     * Model the first run uses with no selection.
     * @nullable
     */
    default_model: string | null
    /**
     * Reasoning effort for that default model.
     * @nullable
     */
    default_effort: string | null
    /** How the chat is billed.
     *
     * * `posthog-gateway` - PostHog credits
     * * `own-subscription` - Own subscription */
    billing: HogBillingEnumApi
}

export interface HogChatModelChoiceApi {
    /**
     * Model to use, or null for the default.
     * @maxLength 255
     * @nullable
     */
    model?: string | null
    /** How to bill the chat, or null for PostHog credits.
     *
     * * `posthog-gateway` - PostHog credits
     * * `own-subscription` - Own subscription */
    billing?: HogBillingEnumApi | null
    /**
     * Reasoning effort, or null for the default.
     * @maxLength 255
     * @nullable
     */
    effort?: string | null
}

export interface HogTaskAttemptApi {
    /** Run ID. */
    id: string
    /** PostHog task that ran. */
    task_id: string
    /**
     * When the run started.
     * @nullable
     */
    started_at: string | null
    /**
     * When the run finished or stopped.
     * @nullable
     */
    finished_at: string | null
    /** Run log as JSON lines. */
    logs: string
    /**
     * Final answer of the run.
     * @nullable
     */
    reply: string | null
    /**
     * Pending follow-up message.
     * @nullable
     */
    followup: string | null
    /**
     * Follow-up the person sent to start this run.
     * @nullable
     */
    followup_text: string | null
    /** Run status, such as 'in_progress', 'completed' or 'cancelled'. */
    status: string
}

export interface HogTaskConversationApi {
    /** Status of the latest run. */
    status: string
    /** Brief the first run started from. */
    brief: string
    /** Runs, oldest first. */
    attempts: HogTaskAttemptApi[]
}

export interface HogTaskMessageApi {
    /** Message ID for safely retrying a follow-up. */
    id?: string
    /**
     * Follow-up message for the task.
     * @maxLength 32000
     */
    text: string
    /**
     * Model for a new run of the task.
     * @maxLength 255
     * @nullable
     */
    model?: string | null
}

/**
 * * `stopped` - stopped
 * * `stopping` - stopping
 * * `unavailable` - unavailable
 */
export type HogStopStatusEnumApi = (typeof HogStopStatusEnumApi)[keyof typeof HogStopStatusEnumApi]

export const HogStopStatusEnumApi = {
    Stopped: 'stopped',
    Stopping: 'stopping',
    Unavailable: 'unavailable',
} as const

export interface HogStopApi {
    /** Whether the runs stopped, are still stopping, or the request could not be saved.
     *
     * * `stopped` - stopped
     * * `stopping` - stopping
     * * `unavailable` - unavailable */
    status: HogStopStatusEnumApi
    /** What happened if the runs could not stop immediately. */
    reason?: string
}

export type HogsTopicsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type HogsTopicsRetrieveParams = {
    /**
     * Character offset in the requested routine result.
     */
    offset?: number
    /**
     * Read a routine result file from this Hog.
     */
    result_path?: string
    /**
     * Include this workflow server's tools, argument schemas and workflow approval states.
     */
    workflow_server_id?: string
}

export type HogsTopicsReadFileParams = {
    /**
     * Character offset to start reading from.
     * @minimum 0
     */
    offset?: number
    /**
     * The file path in the Hog, as listed in the topic's context.files.
     * @minLength 1
     * @maxLength 1024
     */
    path: string
}

export type HogsV1ChangesParams = {
    /**
     * Return each changed Hog once, in one page. Use it for the first load.
     */
    compact?: boolean
    /**
     * Cursor from the previous page. Use 0 for the first load.
     * @minimum 0
     * @maximum 2147483647
     */
    cursor?: number
}

export type HogsV1SourcesPosthogParams = {
    /**
     * Comma-separated kinds, such as 'dashboard,insight'.
     */
    kinds?: string
    /**
     * Text to search for.
     * @maxLength 200
     */
    q?: string
}

export type HogsV1SourcesServerSearchParams = {
    /**
     * Text to search for.
     * @maxLength 200
     */
    q?: string
}

export type HogsV1FileReadParams = {
    /**
     * Revision to read. Defaults to the current revision.
     */
    revision?: number
}
