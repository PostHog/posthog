/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 12 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const HogsTopicsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsListQueryParams = () => zod.object({
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
})

export const HogsTopicsRetrieveParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsRetrieveQueryParams = () => zod.object({
    offset: zod.number().optional().describe('Character offset in the requested routine result.'),
    result_path: zod.string().optional().describe('Read a routine result file from this topic.'),
    workflow_server_id: zod
        .string()
        .optional()
        .describe("Include this workflow server's tools, argument schemas and workflow approval states."),
})

export const HogsTopicsAddContextParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsAddContextBodyTextMax = 500

export const hogsTopicsAddContextBodySourceUrlDefault = ``
export const hogsTopicsAddContextBodySourceUrlMax = 1000

export const hogsTopicsAddContextBodySourceLabelDefault = ``
export const hogsTopicsAddContextBodySourceLabelMax = 120

export const hogsTopicsAddContextBodyInsightShortIdDefault = ``
export const hogsTopicsAddContextBodyInsightShortIdMax = 12

export const hogsTopicsAddContextBodyBetterWhenDefault = `up`
export const hogsTopicsAddContextBodyEffectDefault = `ask`
export const hogsTopicsAddContextBodyActionDefault = ``

export const HogsTopicsAddContextBody = () => zod.object({
    kind: zod
        .enum(['mission', 'goal', 'fact', 'rule'])
        .describe('\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule')
        .describe(
            'What to save: a new mission that replaces the current one, a goal, a fact, or a rule about what you may do.\n\n\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule'
        ),
    text: zod
        .string()
        .max(hogsTopicsAddContextBodyTextMax)
        .describe('The mission, goal, fact or rule, as one clear sentence.'),
    source_url: zod
        .string()
        .max(hogsTopicsAddContextBodySourceUrlMax)
        .default(hogsTopicsAddContextBodySourceUrlDefault)
        .describe(
            'Fact only: the link to the evidence for the fact, such as the URL of the insight, experiment, recording or pull request you read it from.'
        ),
    source_label: zod
        .string()
        .max(hogsTopicsAddContextBodySourceLabelMax)
        .default(hogsTopicsAddContextBodySourceLabelDefault)
        .describe(
            'Fact only: the name of the evidence, such as the insight name or a source the person named. You can give a name without a URL.'
        ),
    insight_short_id: zod
        .string()
        .max(hogsTopicsAddContextBodyInsightShortIdMax)
        .default(hogsTopicsAddContextBodyInsightShortIdDefault)
        .describe('Required for a goal. Find or create a saved insight and give its short ID.'),
    better_when: zod
        .enum(['up', 'down'])
        .describe('\* `up` - Higher is better\n\* `down` - Lower is better')
        .default(hogsTopicsAddContextBodyBetterWhenDefault)
        .describe(
            'Goal only. Use up if a higher value is better or down if a lower value is better.\n\n\* `up` - Higher is better\n\* `down` - Lower is better'
        ),
    effect: zod
        .enum(['ask', 'allow', 'deny'])
        .describe('\* `ask` - ask\n\* `allow` - allow\n\* `deny` - deny')
        .default(hogsTopicsAddContextBodyEffectDefault)
        .describe('Rule only: ask first, allow, or deny.\n\n\* `ask` - ask\n\* `allow` - allow\n\* `deny` - deny'),
    action: zod
        .union([
            zod
                .enum([
                    'start-follow-up',
                    'user-reply',
                    'topic-reply',
                    'slack-reply',
                    'slack-post-general',
                    'github-reply',
                    'linear-reply',
                    'jira-reply',
                    'gitlab-reply',
                    'posthog-reply',
                ])
                .describe(
                    '\* `start-follow-up` - start-follow-up\n\* `user-reply` - user-reply\n\* `topic-reply` - topic-reply\n\* `slack-reply` - slack-reply\n\* `slack-post-general` - slack-post-general\n\* `github-reply` - github-reply\n\* `linear-reply` - linear-reply\n\* `jira-reply` - jira-reply\n\* `gitlab-reply` - gitlab-reply\n\* `posthog-reply` - posthog-reply'
                ),
            zod.enum(['']),
        ])
        .default(hogsTopicsAddContextBodyActionDefault)
        .describe(
            'Required for a rule. Choose an action Hogs can enforce.\n\n\* `start-follow-up` - start-follow-up\n\* `user-reply` - user-reply\n\* `topic-reply` - topic-reply\n\* `slack-reply` - slack-reply\n\* `slack-post-general` - slack-post-general\n\* `github-reply` - github-reply\n\* `linear-reply` - linear-reply\n\* `jira-reply` - jira-reply\n\* `gitlab-reply` - gitlab-reply\n\* `posthog-reply` - posthog-reply'
        ),
})

export const HogsTopicsReadFileParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsReadFileQueryOffsetDefault = 0
export const hogsTopicsReadFileQueryOffsetMin = 0

export const hogsTopicsReadFileQueryPathMax = 1024

export const HogsTopicsReadFileQueryParams = () => zod.object({
    offset: zod
        .number()
        .min(hogsTopicsReadFileQueryOffsetMin)
        .default(hogsTopicsReadFileQueryOffsetDefault)
        .describe('Character offset to start reading from.'),
    path: zod
        .string()
        .min(1)
        .max(hogsTopicsReadFileQueryPathMax)
        .describe("The file path in the Hog, as listed in the topic's context.files."),
})

export const HogsTopicsWriteFileParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsWriteFileBodyRequestIdMax = 200

export const hogsTopicsWriteFileBodyPathMax = 1024

export const hogsTopicsWriteFileBodyTextMax = 1000000

export const HogsTopicsWriteFileBody = () => zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsWriteFileBodyRequestIdMax)
        .describe(
            "A stable ID for this write, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    path: zod
        .string()
        .max(hogsTopicsWriteFileBodyPathMax)
        .describe(
            "Where to save the file in the Hog, as folder and file names separated by '\/', such as 'notes\/summary.md'. A path that already exists gets a new revision with this text."
        ),
    text: zod
        .string()
        .max(hogsTopicsWriteFileBodyTextMax)
        .describe('The full text of the file, up to 1,000,000 characters.'),
})

export const HogsTopicsBindRoutineParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsBindRoutineBodyNameMax = 100

export const hogsTopicsBindRoutineBodyTriggerMax = 200

export const HogsTopicsBindRoutineBody = () => zod.object({
    workflow_id: zod.string().describe('The ID of the PostHog workflow this topic should show as a routine.'),
    name: zod
        .string()
        .max(hogsTopicsBindRoutineBodyNameMax)
        .describe("A short name for the routine, shown in the topic's Routines."),
    trigger: zod
        .string()
        .max(hogsTopicsBindRoutineBodyTriggerMax)
        .describe("When the routine runs, in plain words, for example 'Every day at 09:00 UTC'."),
})

export const HogsTopicsSetScoutEnabledParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsSetScoutEnabledBody = () => zod.object({
    scout_id: zod.string(),
    enabled: zod.boolean(),
})

export const HogsTopicsCreateScoutParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsCreateScoutBodyNameMax = 100

export const hogsTopicsCreateScoutBodyInstructionsMax = 16000

export const hogsTopicsCreateScoutBodyCronMax = 100

export const HogsTopicsCreateScoutBody = () => zod.object({
    name: zod.string().max(hogsTopicsCreateScoutBodyNameMax),
    instructions: zod.string().max(hogsTopicsCreateScoutBodyInstructionsMax),
    cron: zod
        .string()
        .max(hogsTopicsCreateScoutBodyCronMax)
        .optional()
        .describe("Optional five-field schedule in the project's timezone. Defaults to the native scout cadence."),
})

export const HogsTopicsAddSourceParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsAddSourceBodyConnectionRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,63}$')
export const hogsTopicsAddSourceBodyKindRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,39}$')
export const hogsTopicsAddSourceBodyKeyMax = 300

export const hogsTopicsAddSourceBodyLabelMax = 200

export const HogsTopicsAddSourceBody = () => zod.object({
    connection: zod
        .string()
        .regex(hogsTopicsAddSourceBodyConnectionRegExp)
        .describe(
            "The service that holds the source, in lowercase: 'posthog', 'github', 'slack', 'linear', 'jira', 'gitlab', or the MCP server name, such as 'notion' or 'sentry'."
        ),
    kind: zod
        .string()
        .regex(hogsTopicsAddSourceBodyKindRegExp)
        .describe(
            "What the source is, in lowercase: 'dashboard', 'insight', 'flag', 'channel', 'repository', 'project', 'page', 'database' or another short noun."
        ),
    key: zod
        .string()
        .max(hogsTopicsAddSourceBodyKeyMax)
        .describe('The ID the service uses for it, such as a channel ID, a project key or a page ID.'),
    label: zod
        .string()
        .max(hogsTopicsAddSourceBodyLabelMax)
        .describe("The name a person sees, such as '#growth' or 'Pricing'."),
})

export const HogsTopicsAnswerTaskParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsAnswerTaskBodyRequestIdMax = 200

export const hogsTopicsAnswerTaskBodyAnswerMax = 16000

export const HogsTopicsAnswerTaskBody = () => zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsAnswerTaskBodyRequestIdMax)
        .describe(
            "A stable ID for this answer, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    item_id: zod.string().describe('The board item asking for input.'),
    question_run_id: zod.string().describe('The run ID that asked the question.'),
    answer: zod.string().max(hogsTopicsAnswerTaskBodyAnswerMax).describe("The person's answer to the child task."),
})

export const HogsTopicsStartTaskParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsStartTaskBodyRequestIdMax = 200

export const hogsTopicsStartTaskBodyTitleMax = 255

export const hogsTopicsStartTaskBodyBriefMax = 16000

export const hogsTopicsStartTaskBodyCloneItemMax = 200

export const hogsTopicsStartTaskBodyCloneItemRegExp = new RegExp('^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$')
export const hogsTopicsStartTaskBodyCloneMax = 10

export const HogsTopicsStartTaskBody = () => zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsStartTaskBodyRequestIdMax)
        .describe(
            "A stable ID for this request, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    title: zod.string().max(hogsTopicsStartTaskBodyTitleMax).describe('A short title for the task.'),
    brief: zod.string().max(hogsTopicsStartTaskBodyBriefMax).describe('The independent work and expected result.'),
    clone: zod
        .array(zod.string().max(hogsTopicsStartTaskBodyCloneItemMax).regex(hogsTopicsStartTaskBodyCloneItemRegExp))
        .max(hogsTopicsStartTaskBodyCloneMax)
        .optional()
        .describe(
            'Linked GitHub repositories, as owner\/name, to clone before the task starts. Name only the ones the task needs. The task can still clone any other linked repository itself.'
        ),
})

export const HogsTopicsWaitTasksParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsWaitTasksBodyRequestIdMax = 200

export const hogsTopicsWaitTasksBodyItemIdsMax = 20

export const HogsTopicsWaitTasksBody = () => zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsWaitTasksBodyRequestIdMax)
        .describe(
            "A stable ID for this wait, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    item_ids: zod
        .array(zod.string())
        .max(hogsTopicsWaitTasksBodyItemIdsMax)
        .describe('Up to 20 board item IDs to wait for.'),
})
