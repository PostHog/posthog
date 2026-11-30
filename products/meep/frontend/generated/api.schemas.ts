/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface MeepTopicApi {
    readonly id: string
    /** @maxLength 255 */
    title: string
    mission: string
    /** @nullable */
    readonly conversation_id: string | null
    readonly created_at: string
}

export interface PaginatedMeepTopicListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MeepTopicApi[]
}

export type MeepTopicDetailsApiContext = { [key: string]: unknown }

export interface MeepTopicDetailsApi {
    readonly id: string
    /** @maxLength 255 */
    title: string
    mission: string
    /** @nullable */
    readonly conversation_id: string | null
    readonly created_at: string
    readonly context: MeepTopicDetailsApiContext
}

/**
 * * `goal` - goal
 * * `fact` - fact
 * * `rule` - rule
 */
export type MeepContextKindEnumApi = (typeof MeepContextKindEnumApi)[keyof typeof MeepContextKindEnumApi]

export const MeepContextKindEnumApi = {
    Goal: 'goal',
    Fact: 'fact',
    Rule: 'rule',
} as const

/**
 * * `ask` - ask
 * * `allow` - allow
 * * `deny` - deny
 */
export type MeepRuleEffectEnumApi = (typeof MeepRuleEffectEnumApi)[keyof typeof MeepRuleEffectEnumApi]

export const MeepRuleEffectEnumApi = {
    Ask: 'ask',
    Allow: 'allow',
    Deny: 'deny',
} as const

export interface MeepContextAddApi {
    /** What to add: a goal, a fact, or a rule about what you may do.
     *
     * * `goal` - goal
     * * `fact` - fact
     * * `rule` - rule */
    kind: MeepContextKindEnumApi
    /**
     * The goal, fact or rule, as one clear sentence.
     * @maxLength 500
     */
    text: string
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
    effect?: MeepRuleEffectEnumApi
    /**
     * Rule only: the kind of action, such as 'feature-flag-change'.
     * @maxLength 80
     */
    action?: string
}

export interface MeepContextApi {
    kind: string
    id: string
    text: string
}

export interface MeepConversationBindingApi {
    task_id: string
}

export interface MeepRoutineBindApi {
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

export interface MeepRoutineApi {
    /** The topic-local routine key. */
    id: string
    name: string
    trigger: string
    workflow_id: string
}

export interface MeepScoutStatusApi {
    scout_id: string
    enabled: boolean
}

export interface MeepScoutApi {
    id: string
    name: string
    skill_name: string
    enabled: boolean
}

export interface MeepScoutCreateApi {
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

export interface MeepSourceAddApi {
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

export interface MeepSourceApi {
    /** The service that holds the source. */
    connection: string
    /** What the source is. */
    kind: string
    /** The ID the service uses for it. */
    key: string
    /** The name a person sees. */
    label: string
}

export interface MeepTaskAnswerApi {
    /** A stable ID for this answer, reused when retrying. */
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

export interface MeepTaskStartResultApi {
    /** The created board item ID. */
    item_id: string
    /** The child task ID. */
    task_id: string
    /** The child run ID. */
    run_id: string
}

export interface MeepTaskStartApi {
    /** A stable ID for this request, reused when retrying. */
    request_id: string
    /**
     * A short title for the board task.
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

export interface MeepTaskWaitApi {
    /** A stable ID for this wait, reused when retrying. */
    request_id: string
    /**
     * Up to 20 board item IDs to wait for.
     * @maxItems 20
     */
    item_ids: string[]
}

export interface MeepTaskWaitResultApi {
    /** The wait status. */
    status: string
    /** The selected board item IDs. */
    item_ids: string[]
}

export type MeepTopicsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type MeepTopicsRetrieveParams = {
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
