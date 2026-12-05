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

export type HogsTopicDetailsApiContext = { [key: string]: unknown }

export interface HogsTopicDetailsApi {
    readonly id: string
    /** @maxLength 255 */
    title: string
    mission: string
    /** @nullable */
    readonly conversation_id: string | null
    readonly created_at: string
    readonly context: HogsTopicDetailsApiContext
}

/**
 * * `mission` - mission
 * * `goal` - goal
 * * `fact` - fact
 * * `rule` - rule
 */
export type HogsContextKindEnumApi = (typeof HogsContextKindEnumApi)[keyof typeof HogsContextKindEnumApi]

export const HogsContextKindEnumApi = {
    Mission: 'mission',
    Goal: 'goal',
    Fact: 'fact',
    Rule: 'rule',
} as const

/**
 * * `ask` - ask
 * * `allow` - allow
 * * `deny` - deny
 */
export type HogsRuleEffectEnumApi = (typeof HogsRuleEffectEnumApi)[keyof typeof HogsRuleEffectEnumApi]

export const HogsRuleEffectEnumApi = {
    Ask: 'ask',
    Allow: 'allow',
    Deny: 'deny',
} as const

export interface HogsContextAddApi {
    /** What to save: a new mission that replaces the current one, a goal, a fact, or a rule about what you may do.
     *
     * * `mission` - mission
     * * `goal` - goal
     * * `fact` - fact
     * * `rule` - rule */
    kind: HogsContextKindEnumApi
    /**
     * The mission, goal, fact or rule, as one clear sentence.
     * @maxLength 500
     */
    text: string
    /**
     * Fact only: the link to the evidence for the fact, such as the URL of the insight, experiment, recording or pull request you read it from.
     * @maxLength 1000
     */
    source_url?: string
    /**
     * Fact only: the name a person sees for the evidence, such as the insight name.
     * @maxLength 120
     */
    source_label?: string
    /** Goal only: the latest measured value. */
    current?: number
    /** Goal only: the value to reach or stay under. */
    target?: number
    /**
     * Goal only: the unit, such as 'per week'.
     * @maxLength 40
     */
    unit?: string
    /** Rule only: ask first, allow, or deny.
     *
     * * `ask` - ask
     * * `allow` - allow
     * * `deny` - deny */
    effect?: HogsRuleEffectEnumApi
    /**
     * Rule only: the kind of action, such as 'feature-flag-change'.
     * @maxLength 80
     */
    action?: string
}

export interface HogsContextApi {
    kind: string
    id: string
    text: string
}

export interface HogsConversationBindingApi {
    task_id: string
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

export interface HogsTaskAnswerApi {
    /**
     * A stable ID for this answer, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'.
     * @maxLength 200
     */
    request_id: string
    /** The board item asking for input. */
    item_id: string
    /** The run ID that asked the question. */
    question_run_id: string
    /**
     * The person's answer to the child task.
     * @maxLength 16000
     */
    answer: string
}

export interface HogsTaskStartResultApi {
    /** The created board item ID. */
    item_id: string
    /** The child task ID. */
    task_id: string
    /** The child run ID. */
    run_id: string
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
 */
export type HogsTaskStartStatusEnumApi = (typeof HogsTaskStartStatusEnumApi)[keyof typeof HogsTaskStartStatusEnumApi]

export const HogsTaskStartStatusEnumApi = {
    Started: 'started',
    NeedsApproval: 'needs_approval',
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
    /** started: the task runs now. needs_approval: a rule asks the person to approve new tasks, so the task waits in Needs you and has no run yet. It starts when the person approves it.
     *
     * * `started` - started
     * * `needs_approval` - needs_approval */
    status: HogsTaskStartStatusEnumApi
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
     * Read a routine result file from this topic.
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
