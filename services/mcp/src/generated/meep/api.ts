/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 10 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const MeepTopicsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MeepTopicsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const MeepTopicsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MeepTopicsRetrieveQueryParams = () => zod.object({
    offset: zod.number().optional().describe('Character offset in the requested routine result.'),
    result_path: zod.string().optional().describe('Read a routine result file from this topic.'),
    workflow_server_id: zod
        .string()
        .optional()
        .describe("Include this workflow server's tools, argument schemas and workflow approval states."),
})

export const MeepTopicsAddContextParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsAddContextBodyTextMax = 500

export const meepTopicsAddContextBodyUnitDefault = ``
export const meepTopicsAddContextBodyUnitMax = 40

export const meepTopicsAddContextBodyEffectDefault = `ask`
export const meepTopicsAddContextBodyActionDefault = ``
export const meepTopicsAddContextBodyActionMax = 80

export const MeepTopicsAddContextBody = () => zod.object({
    kind: zod
        .enum(['goal', 'fact', 'rule'])
        .describe('\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule')
        .describe(
            'What to add: a goal, a fact, or a rule about what you may do.\n\n\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule'
        ),
    text: zod.string().max(meepTopicsAddContextBodyTextMax).describe('The goal, fact or rule, as one clear sentence.'),
    current: zod.number().optional().describe('Goal only: the latest measured value.'),
    target: zod.number().optional().describe('Goal only: the value to reach or stay under.'),
    unit: zod
        .string()
        .max(meepTopicsAddContextBodyUnitMax)
        .default(meepTopicsAddContextBodyUnitDefault)
        .describe("Goal only: the unit, such as 'per week'."),
    effect: zod
        .enum(['ask', 'allow', 'deny'])
        .describe('\* `ask` - ask\n\* `allow` - allow\n\* `deny` - deny')
        .default(meepTopicsAddContextBodyEffectDefault)
        .describe('Rule only: ask first, allow, or deny.\n\n\* `ask` - ask\n\* `allow` - allow\n\* `deny` - deny'),
    action: zod
        .string()
        .max(meepTopicsAddContextBodyActionMax)
        .default(meepTopicsAddContextBodyActionDefault)
        .describe("Rule only: the kind of action, such as 'feature-flag-change'."),
})

export const MeepTopicsBindRoutineParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsBindRoutineBodyNameMax = 100

export const meepTopicsBindRoutineBodyTriggerMax = 200

export const MeepTopicsBindRoutineBody = () => zod.object({
    workflow_id: zod.string().describe('The ID of the PostHog workflow this topic should show as a routine.'),
    name: zod
        .string()
        .max(meepTopicsBindRoutineBodyNameMax)
        .describe("A short name for the routine, shown in the topic's Routines."),
    trigger: zod
        .string()
        .max(meepTopicsBindRoutineBodyTriggerMax)
        .describe("When the routine runs, in plain words, for example 'Every day at 09:00 UTC'."),
})

export const MeepTopicsSetScoutEnabledParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MeepTopicsSetScoutEnabledBody = () => zod.object({
    scout_id: zod.string(),
    enabled: zod.boolean(),
})

export const MeepTopicsCreateScoutParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsCreateScoutBodyNameMax = 100

export const meepTopicsCreateScoutBodyInstructionsMax = 16000

export const meepTopicsCreateScoutBodyCronMax = 100

export const MeepTopicsCreateScoutBody = () => zod.object({
    name: zod.string().max(meepTopicsCreateScoutBodyNameMax),
    instructions: zod.string().max(meepTopicsCreateScoutBodyInstructionsMax),
    cron: zod
        .string()
        .max(meepTopicsCreateScoutBodyCronMax)
        .optional()
        .describe("Optional five-field schedule in the project's timezone. Defaults to the native scout cadence."),
})

export const MeepTopicsAddSourceParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsAddSourceBodyConnectionRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,63}$')
export const meepTopicsAddSourceBodyKindRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,39}$')
export const meepTopicsAddSourceBodyKeyMax = 300

export const meepTopicsAddSourceBodyLabelMax = 200

export const MeepTopicsAddSourceBody = () => zod.object({
    connection: zod
        .string()
        .regex(meepTopicsAddSourceBodyConnectionRegExp)
        .describe(
            "The service that holds the source, in lowercase: 'posthog', 'github', 'slack', 'linear', 'jira', 'gitlab', or the MCP server name, such as 'notion' or 'sentry'."
        ),
    kind: zod
        .string()
        .regex(meepTopicsAddSourceBodyKindRegExp)
        .describe(
            "What the source is, in lowercase: 'dashboard', 'insight', 'flag', 'channel', 'repository', 'project', 'page', 'database' or another short noun."
        ),
    key: zod
        .string()
        .max(meepTopicsAddSourceBodyKeyMax)
        .describe('The ID the service uses for it, such as a channel ID, a project key or a page ID.'),
    label: zod
        .string()
        .max(meepTopicsAddSourceBodyLabelMax)
        .describe("The name a person sees, such as '#growth' or 'Pricing'."),
})

export const MeepTopicsAnswerTaskParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsAnswerTaskBodyAnswerMax = 16000

export const MeepTopicsAnswerTaskBody = () => zod.object({
    request_id: zod.string().describe('A stable ID for this answer, reused when retrying.'),
    item_id: zod.string().describe('The board item asking for input.'),
    question_run_id: zod.string().describe('The run ID that asked the question.'),
    answer: zod.string().max(meepTopicsAnswerTaskBodyAnswerMax).describe("The person's answer to the child task."),
})

export const MeepTopicsStartTaskParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsStartTaskBodyTitleMax = 255

export const meepTopicsStartTaskBodyBriefMax = 16000

export const meepTopicsStartTaskBodyCloneItemMax = 200

export const meepTopicsStartTaskBodyCloneItemRegExp = new RegExp('^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$')
export const meepTopicsStartTaskBodyCloneMax = 10

export const MeepTopicsStartTaskBody = () => zod.object({
    request_id: zod.string().describe('A stable ID for this request, reused when retrying.'),
    title: zod.string().max(meepTopicsStartTaskBodyTitleMax).describe('A short title for the board task.'),
    brief: zod.string().max(meepTopicsStartTaskBodyBriefMax).describe('The independent work and expected result.'),
    clone: zod
        .array(zod.string().max(meepTopicsStartTaskBodyCloneItemMax).regex(meepTopicsStartTaskBodyCloneItemRegExp))
        .max(meepTopicsStartTaskBodyCloneMax)
        .optional()
        .describe(
            'Linked GitHub repositories, as owner\/name, to clone before the task starts. Name only the ones the task needs. The task can still clone any other linked repository itself.'
        ),
})

export const MeepTopicsWaitTasksParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const meepTopicsWaitTasksBodyItemIdsMax = 20

export const MeepTopicsWaitTasksBody = () => zod.object({
    request_id: zod.string().describe('A stable ID for this wait, reused when retrying.'),
    item_ids: zod
        .array(zod.string())
        .max(meepTopicsWaitTasksBodyItemIdsMax)
        .describe('Up to 20 board item IDs to wait for.'),
})
