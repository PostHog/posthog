/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 16 enabled ops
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
    result_path: zod.string().optional().describe('Read a routine result file from this Hog.'),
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

export const hogsTopicsAddContextBodyFactOnlyDefault = false
export const hogsTopicsAddContextBodyConnectorForDefault = `chat`
export const hogsTopicsAddContextBodyTextMax = 500

export const hogsTopicsAddContextBodySourceUrlDefault = ``
export const hogsTopicsAddContextBodySourceUrlMax = 1000

export const hogsTopicsAddContextBodySourceLabelDefault = ``
export const hogsTopicsAddContextBodySourceLabelMax = 120

export const hogsTopicsAddContextBodyInsightShortIdDefault = ``
export const hogsTopicsAddContextBodyInsightShortIdMax = 12

export const hogsTopicsAddContextBodyEffectDefault = `ask`
export const hogsTopicsAddContextBodyActionDefault = ``

export const HogsTopicsAddContextBody = () => zod.object({
    kind: zod
        .enum(['mission', 'goal', 'fact', 'rule', 'connector', 'repository_access'])
        .describe(
            '\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule\n\* `connector` - connector\n\* `repository_access` - repository access'
        )
        .describe(
            'Save a mission, goal, fact or rule, or request connector or repository access from the person.\n\n\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `rule` - rule\n\* `connector` - connector\n\* `repository_access` - repository access'
        ),
    origin: zod
        .enum(['owner_said', 'data'])
        .describe('\* `owner_said` - Stated by the owner\n\* `data` - Found in data')
        .optional()
        .describe(
            'Required for a fact. Use owner_said for what the person just told you, or data for what you found.\n\n\* `owner_said` - Stated by the owner\n\* `data` - Found in data'
        ),
    fact_only: zod
        .boolean()
        .default(hogsTopicsAddContextBodyFactOnlyDefault)
        .describe('Use true only if the person just shared a fact and asked for nothing else.'),
    connector_server_id: zod
        .string()
        .optional()
        .describe("For a connection request, give the service ID from the Hog's connection status list."),
    connector_for: zod
        .enum(['chat', 'tasks', 'watches', 'routines'])
        .describe('\* `chat` - chat\n\* `tasks` - tasks\n\* `watches` - watches\n\* `routines` - routines')
        .default(hogsTopicsAddContextBodyConnectorForDefault)
        .describe(
            'Where the connection is needed. Use watches or routines only for work that runs in the background.\n\n\* `chat` - chat\n\* `tasks` - tasks\n\* `watches` - watches\n\* `routines` - routines'
        ),
    text: zod
        .string()
        .max(hogsTopicsAddContextBodyTextMax)
        .describe(
            'For a mission, name the area to own in one sentence of at most 120 characters. Save limits separately. For the github-other-repositories rule, give just owner\/repository. For a goal, use one clause of at most 90 characters without numbers. For other kinds, enter the context sentence or GitHub repository as owner\/repository. Leave it empty for a connection request.'
        ),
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
            'Fact only: the name of the evidence, such as the insight name or a source the person named. A name without a URL is enough.'
        ),
    insight_short_id: zod
        .string()
        .max(hogsTopicsAddContextBodyInsightShortIdMax)
        .default(hogsTopicsAddContextBodyInsightShortIdDefault)
        .describe('Required for a goal. Find or create a saved insight and give its short ID.'),
    better_when: zod
        .enum(['up', 'down'])
        .describe('\* `up` - Higher is better\n\* `down` - Lower is better')
        .optional()
        .describe(
            'Required for a goal. Use up if a higher value is better or down if a lower value is better.\n\n\* `up` - Higher is better\n\* `down` - Lower is better'
        ),
    role: zod
        .enum(['primary', 'secondary'])
        .describe('\* `primary` - Primary\n\* `secondary` - Secondary')
        .optional()
        .describe(
            'Required for a goal. Choose primary or secondary.\n\n\* `primary` - Primary\n\* `secondary` - Secondary'
        ),
    period: zod
        .enum(['day', 'week', 'month'])
        .describe('\* `day` - Day\n\* `week` - Week\n\* `month` - Month')
        .optional()
        .describe(
            'Goal only: use day, week, or month if the person asked for it. Otherwise omit it.\n\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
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
                    'github-other-repositories',
                    'github-merge',
                ])
                .describe(
                    '\* `start-follow-up` - start-follow-up\n\* `user-reply` - user-reply\n\* `topic-reply` - topic-reply\n\* `slack-reply` - slack-reply\n\* `slack-post-general` - slack-post-general\n\* `github-reply` - github-reply\n\* `linear-reply` - linear-reply\n\* `jira-reply` - jira-reply\n\* `gitlab-reply` - gitlab-reply\n\* `posthog-reply` - posthog-reply\n\* `github-other-repositories` - github-other-repositories\n\* `github-merge` - github-merge'
                ),
            zod.enum(['']),
        ])
        .default(hogsTopicsAddContextBodyActionDefault)
        .describe(
            'Required for a rule. For one repository only, use github-other-repositories and deny. To leave merging to the person, use github-merge and deny.\n\n\* `start-follow-up` - start-follow-up\n\* `user-reply` - user-reply\n\* `topic-reply` - topic-reply\n\* `slack-reply` - slack-reply\n\* `slack-post-general` - slack-post-general\n\* `github-reply` - github-reply\n\* `linear-reply` - linear-reply\n\* `jira-reply` - jira-reply\n\* `gitlab-reply` - gitlab-reply\n\* `posthog-reply` - posthog-reply\n\* `github-other-repositories` - github-other-repositories\n\* `github-merge` - github-merge'
        ),
})

export const HogsTopicsEditInChatParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsEditInChatBodyCommandOneTwoTextMax = 90

export const hogsTopicsEditInChatBodyCommandOneTwoInsightShortIdMax = 12

export const HogsTopicsEditInChatBody = () => zod.object({
    request_id: zod.string().describe('ID for this change. Reuse it when retrying.'),
    command: zod
        .union([
            zod
                .object({
                    mission: zod
                        .string()
                        .describe(
                            "New mission in the person's own words. Keep their pronouns, such as tell me. Use you if addressing them. Never refer to them as the owner."
                        ),
                    expected: zod
                        .string()
                        .nullish()
                        .describe('Mission the person edited. A different current mission rejects the change.'),
                    kind: zod.enum(['SetMission']).describe('Command kind.'),
                })
                .describe('Change the mission.'),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    text: zod
                        .string()
                        .max(hogsTopicsEditInChatBodyCommandOneTwoTextMax)
                        .describe('One clause describing the goal, without numbers.'),
                    insight_short_id: zod
                        .string()
                        .max(hogsTopicsEditInChatBodyCommandOneTwoInsightShortIdMax)
                        .describe('Short ID of a saved insight in the project.'),
                    better_when: zod
                        .enum(['up', 'down'])
                        .describe('\* `up` - Higher is better\n\* `down` - Lower is better'),
                    period: zod
                        .union([
                            zod
                                .enum(['day', 'week', 'month'])
                                .describe('\* `day` - Day\n\* `week` - Week\n\* `month` - Month'),
                            zod.null(),
                        ])
                        .optional()
                        .describe(
                            'New period chosen by the person.\n\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
                        ),
                    kind: zod.enum(['EditGoal']).describe('Command kind.'),
                })
                .describe('Save a goal’s text, insight, direction, and optional new rhythm together.'),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    role: zod
                        .enum(['primary', 'secondary'])
                        .describe('\* `primary` - Primary\n\* `secondary` - Secondary')
                        .describe('The role for this goal.\n\n\* `primary` - Primary\n\* `secondary` - Secondary'),
                    kind: zod.enum(['SetGoalRole']).describe('Command kind.'),
                })
                .describe('Promote a goal and demote the previous primary.'),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    period: zod
                        .enum(['day', 'week', 'month'])
                        .describe('\* `day` - Day\n\* `week` - Week\n\* `month` - Month')
                        .describe(
                            'Period chosen by the person.\n\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
                        ),
                    kind: zod.enum(['SetGoalRhythm']).describe('Command kind.'),
                })
                .describe("Set the goal's comparison period."),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    promote: zod.string().nullish().describe('Secondary goal to promote.'),
                    kind: zod.enum(['RemoveGoal']).describe('Command kind.'),
                })
                .describe('Remove a goal and promote a replacement if needed.'),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    kind: zod.enum(['DismissGoalRhythm']).describe('Command kind.'),
                })
                .describe('Dismiss the current rhythm suggestion.'),
            zod
                .object({
                    goal: zod.string().describe('Goal ID.'),
                    kind: zod.enum(['AcceptGoalBaseline']).describe('Command kind.'),
                })
                .describe('Use recent complete periods to learn a new normal range.'),
            zod
                .object({
                    fact: zod.string().describe('Fact to remove.'),
                    kind: zod.enum(['RemoveFact']).describe('Command kind.'),
                })
                .describe('Remove a fact.'),
            zod
                .object({
                    fact: zod.string().describe('Fact to restore.'),
                    kind: zod.enum(['RestoreFact']).describe('Command kind.'),
                })
                .describe('Restore a removed fact.'),
            zod
                .object({
                    source: zod.string().describe('Source link to remove.'),
                    kind: zod.enum(['RemoveContextSource']).describe('Command kind.'),
                })
                .describe('Unlink a source.'),
            zod
                .object({
                    name: zod.string().describe('New name.'),
                    kind: zod.enum(['RenameTopic']).describe('Command kind.'),
                })
                .describe('Rename the Hog.'),
            zod
                .object({
                    icon: zod
                        .object({
                            hedgehog: zod.string().describe("Portrait name, such as 'classic' or 'wizard'."),
                            color: zod.string().describe("Background color name, such as 'ink' or 'teal'."),
                        })
                        .describe('New icon.'),
                    kind: zod.enum(['SetTopicIcon']).describe('Command kind.'),
                })
                .describe('Change the portrait and color.'),
            zod
                .object({
                    weekly_usd: zod
                        .number()
                        .min(1)
                        .nullable()
                        .describe('Weekly limit of at least $1. Null means no limit.'),
                    kind: zod.enum(['SetBudget']).describe('Command kind.'),
                })
                .describe('Set the Hog’s weekly budget.'),
        ])
        .describe('The change requested by the person.'),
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

export const HogsTopicsRespondToNeedParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsRespondToNeedBodyOptionMax = 32

export const HogsTopicsRespondToNeedBody = () => zod.object({
    need_id: zod.string().describe('Card ID the person is answering.'),
    option: zod.string().max(hogsTopicsRespondToNeedBodyOptionMax).describe('An option offered by the card.'),
})

export const HogsTopicsRespondToProposalParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsRespondToProposalBody = () => zod.object({
    proposal_id: zod.string().describe('ID of the open proposal the person answered.'),
    approve: zod.boolean().describe('True to approve. False to decline.'),
})

export const HogsTopicsReportNextStepParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const hogsTopicsReportNextStepBodyTextMax = 200

export const hogsTopicsReportNextStepBodyProductChangeOneTextMax = 400

export const hogsTopicsReportNextStepBodyProductChangeOneBasisIdMax = 250

export const HogsTopicsReportNextStepBody = () => zod.object({
    next_step: zod
        .enum(['look_deeper', 'change_product', 'ask_person'])
        .describe(
            '\* `look_deeper` - Check the report\n\* `change_product` - Propose a product change\n\* `ask_person` - Ask a question'
        )
        .describe(
            'Choose one follow-up to suggest.\n\n\* `look_deeper` - Check the report\n\* `change_product` - Propose a product change\n\* `ask_person` - Ask a question'
        ),
    text: zod
        .string()
        .max(hogsTopicsReportNextStepBodyTextMax)
        .optional()
        .describe('For a question or a check, give one short sentence.'),
    product_change: zod
        .object({
            text: zod
                .string()
                .max(hogsTopicsReportNextStepBodyProductChangeOneTextMax)
                .describe('The product change and the condition where it applies.'),
            effect: zod
                .enum(['moves_measure', 'fixes_tracking', 'adds_data'])
                .describe(
                    '\* `moves_measure` - Moves the measure\n\* `fixes_tracking` - Restores missing events\n\* `adds_data` - Adds data for a later check'
                )
                .describe(
                    'What the change should do.\n\n\* `moves_measure` - Moves the measure\n\* `fixes_tracking` - Restores missing events\n\* `adds_data` - Adds data for a later check'
                ),
            basis_id: zod
                .string()
                .max(hogsTopicsReportNextStepBodyProductChangeOneBasisIdMax)
                .describe('The ID of the report being reviewed.'),
        })
        .optional()
        .describe('Use for a product change.'),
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

export const hogsTopicsCreateScoutBodyConnectorServerIdsMax = 10

export const hogsTopicsCreateScoutBodyInsightShortIdMax = 12

export const hogsTopicsCreateScoutBodyCronMax = 100

export const HogsTopicsCreateScoutBody = () => zod.object({
    name: zod.string().max(hogsTopicsCreateScoutBodyNameMax),
    instructions: zod.string().max(hogsTopicsCreateScoutBodyInstructionsMax),
    connector_server_ids: zod
        .array(zod.string())
        .max(hogsTopicsCreateScoutBodyConnectorServerIdsMax)
        .optional()
        .describe(
            'List IDs from the connection status list for services this watch needs. Each must be usable by watches.'
        ),
    insight_short_id: zod
        .string()
        .max(hogsTopicsCreateScoutBodyInsightShortIdMax)
        .optional()
        .describe(
            "Give the saved insight's short ID if this Scout checks one. Goals already check their own insights."
        ),
    cron: zod
        .string()
        .max(hogsTopicsCreateScoutBodyCronMax)
        .optional()
        .describe("Optional five-field schedule in the project's timezone. Defaults to the native scout cadence."),
})

export const HogsTopicsSetScoutEnabledFromChatParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsSetScoutEnabledFromChatBody = () => zod.object({
    scout_id: zod.string(),
    enabled: zod.boolean(),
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

export const HogsTopicsStopWorkParams = () => zod.object({
    id: zod.string(),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const HogsTopicsStopWorkBody = () => zod.object({
    task: zod.string().optional().describe('A task in this Hog, or omit to stop its active work.'),
})
