/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const hogsTopicsCreateBodyTitleMax = 255

export const HogsTopicsCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(hogsTopicsCreateBodyTitleMax),
    mission: zod.string(),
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

export const HogsTopicsAddContextBody = /* @__PURE__ */ zod.object({
    kind: zod
        .enum(['mission', 'goal', 'fact', 'connector', 'repository_access', 'posthog_access'])
        .describe(
            '\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `connector` - connector\n\* `repository_access` - repository access\n\* `posthog_access` - PostHog access'
        )
        .describe(
            'Save context or ask the person for connector, repository, or PostHog access.\n\n\* `mission` - mission\n\* `goal` - goal\n\* `fact` - fact\n\* `connector` - connector\n\* `repository_access` - repository access\n\* `posthog_access` - PostHog access'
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
        .uuid()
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
            'For a mission, name the area to own in one sentence of at most 120 characters. Save limits separately. For a goal, use one clause of at most 90 characters without numbers. For other kinds, enter the context sentence or GitHub repository as owner\/repository. Leave it empty for a connection request. For PostHog access, use the write area ID.'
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
})

export const hogsTopicsEditInChatBodyCommandOneTwoTextMax = 90

export const hogsTopicsEditInChatBodyCommandOneTwoInsightShortIdMax = 12

export const HogsTopicsEditInChatBody = /* @__PURE__ */ zod.object({
    request_id: zod.uuid().describe('ID for this change. Reuse it when retrying.'),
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
                    goal: zod.uuid().describe('Goal ID.'),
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
                    goal: zod.uuid().describe('Goal ID.'),
                    role: zod
                        .enum(['primary', 'secondary'])
                        .describe('\* `primary` - Primary\n\* `secondary` - Secondary')
                        .describe('The role for this goal.\n\n\* `primary` - Primary\n\* `secondary` - Secondary'),
                    kind: zod.enum(['SetGoalRole']).describe('Command kind.'),
                })
                .describe('Promote a goal and demote the previous primary.'),
            zod
                .object({
                    goal: zod.uuid().describe('Goal ID.'),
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
                    goal: zod.uuid().describe('Goal ID.'),
                    promote: zod.uuid().nullish().describe('Secondary goal to promote.'),
                    kind: zod.enum(['RemoveGoal']).describe('Command kind.'),
                })
                .describe('Remove a goal and promote a replacement if needed.'),
            zod
                .object({
                    goal: zod.uuid().describe('Goal ID.'),
                    kind: zod.enum(['DismissGoalRhythm']).describe('Command kind.'),
                })
                .describe('Dismiss the current rhythm suggestion.'),
            zod
                .object({
                    goal: zod.uuid().describe('Goal ID.'),
                    kind: zod.enum(['AcceptGoalBaseline']).describe('Command kind.'),
                })
                .describe('Use recent complete periods to learn a new normal range.'),
            zod
                .object({
                    fact: zod.uuid().describe('Fact to remove.'),
                    kind: zod.enum(['RemoveFact']).describe('Command kind.'),
                })
                .describe('Remove a fact.'),
            zod
                .object({
                    fact: zod.uuid().describe('Fact to restore.'),
                    kind: zod.enum(['RestoreFact']).describe('Command kind.'),
                })
                .describe('Restore a removed fact.'),
            zod
                .object({
                    source: zod.uuid().describe('Source link to remove.'),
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
            zod
                .object({
                    key: zod.string().describe('Stable permission key from the Hog.'),
                    value: zod
                        .enum(['Allow', 'Ask', 'Deny'])
                        .describe('\* `Allow` - Allow\n\* `Ask` - Ask\n\* `Deny` - Deny')
                        .describe('New permission value.\n\n\* `Allow` - Allow\n\* `Ask` - Ask\n\* `Deny` - Deny'),
                    detail: zod
                        .array(zod.string())
                        .optional()
                        .describe('Linked repository names for a repository limit.'),
                    kind: zod.enum(['SetPermission']).describe('Command kind.'),
                })
                .describe('Set one permission.'),
        ])
        .describe('The change requested by the person.'),
})

export const HogsTopicsConversationCreateBody = /* @__PURE__ */ zod.object({
    task_id: zod.uuid(),
})

export const hogsTopicsWriteFileBodyRequestIdMax = 200

export const hogsTopicsWriteFileBodyPathMax = 1024

export const hogsTopicsWriteFileBodyTextMax = 1000000

export const HogsTopicsWriteFileBody = /* @__PURE__ */ zod.object({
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

export const hogsTopicsRespondToNeedBodyOptionMax = 32

export const HogsTopicsRespondToNeedBody = /* @__PURE__ */ zod.object({
    need_id: zod.uuid().describe('Card ID the person is answering.'),
    option: zod.string().max(hogsTopicsRespondToNeedBodyOptionMax).describe('An option offered by the card.'),
})

export const hogsTopicsWithdrawNeedBodyReasonMax = 200

export const HogsTopicsWithdrawNeedBody = /* @__PURE__ */ zod.object({
    need_id: zod.uuid().describe("ID of the Hog's open request."),
    reason: zod
        .string()
        .max(hogsTopicsWithdrawNeedBodyReasonMax)
        .describe('One short sentence explaining why the request is stale.'),
})

export const HogsTopicsRespondToProposalBody = /* @__PURE__ */ zod.object({
    proposal_id: zod.uuid().describe('ID of the open proposal the person answered.'),
    approve: zod.boolean().describe('True to approve. False to decline.'),
})

export const hogsTopicsReportNextStepBodyTextMax = 200

export const hogsTopicsReportNextStepBodyProductChangeOneTextMax = 400

export const hogsTopicsReportNextStepBodyProductChangeOneBasisIdMax = 250

export const HogsTopicsReportNextStepBody = /* @__PURE__ */ zod.object({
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

export const hogsTopicsBindRoutineBodyNameMax = 100

export const hogsTopicsBindRoutineBodyTriggerMax = 200

export const HogsTopicsBindRoutineBody = /* @__PURE__ */ zod.object({
    workflow_id: zod.uuid().describe('The ID of the PostHog workflow this topic should show as a routine.'),
    name: zod
        .string()
        .max(hogsTopicsBindRoutineBodyNameMax)
        .describe("A short name for the routine, shown in the topic's Routines."),
    trigger: zod
        .string()
        .max(hogsTopicsBindRoutineBodyTriggerMax)
        .describe("When the routine runs, in plain words, for example 'Every day at 09:00 UTC'."),
})

export const HogsTopicsSetScoutEnabledBody = /* @__PURE__ */ zod.object({
    scout_id: zod.uuid(),
    enabled: zod.boolean(),
})

export const hogsTopicsCreateScoutBodyNameMax = 100

export const hogsTopicsCreateScoutBodyInstructionsMax = 16000

export const hogsTopicsCreateScoutBodyConnectorServerIdsMax = 10

export const hogsTopicsCreateScoutBodyInsightShortIdMax = 12

export const hogsTopicsCreateScoutBodyCronMax = 100

export const HogsTopicsCreateScoutBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(hogsTopicsCreateScoutBodyNameMax),
    instructions: zod.string().max(hogsTopicsCreateScoutBodyInstructionsMax),
    connector_server_ids: zod
        .array(zod.uuid())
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

export const HogsTopicsSetScoutEnabledFromChatBody = /* @__PURE__ */ zod.object({
    scout_id: zod.uuid(),
    enabled: zod.boolean(),
})

export const hogsTopicsAddSourceBodyConnectionRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,63}$')
export const hogsTopicsAddSourceBodyKindRegExp = new RegExp('^[a-z0-9][a-z0-9_-]{0,39}$')
export const hogsTopicsAddSourceBodyKeyMax = 300

export const hogsTopicsAddSourceBodyLabelMax = 200

export const HogsTopicsAddSourceBody = /* @__PURE__ */ zod.object({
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

export const hogsTopicsStartTaskBodyRequestIdMax = 200

export const hogsTopicsStartTaskBodyTitleMax = 255

export const hogsTopicsStartTaskBodyBriefMax = 16000

export const hogsTopicsStartTaskBodyCloneItemMax = 200

export const hogsTopicsStartTaskBodyCloneItemRegExp = new RegExp('^[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+$')
export const hogsTopicsStartTaskBodyCloneMax = 10

export const HogsTopicsStartTaskBody = /* @__PURE__ */ zod.object({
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

export const hogsTopicsWaitTasksBodyRequestIdMax = 200

export const hogsTopicsWaitTasksBodyItemIdsMax = 20

export const HogsTopicsWaitTasksBody = /* @__PURE__ */ zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsWaitTasksBodyRequestIdMax)
        .describe(
            "A stable ID for this wait, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    item_ids: zod
        .array(zod.uuid())
        .max(hogsTopicsWaitTasksBodyItemIdsMax)
        .describe('Up to 20 board item IDs to wait for.'),
})

export const HogsTopicsStopWorkBody = /* @__PURE__ */ zod.object({
    task: zod.uuid().optional().describe('A task in this Hog, or omit to stop its active work.'),
})

/**
 * Apply up to 64 commands in order. Reuse a command ID to retry it; an applied ID is not applied twice.
 * @summary Apply Hog commands
 */

export const hogsV1CommandsBodyCommandsItemCommandOneOnefiveStartDefault = true
export const hogsV1CommandsBodyCommandsItemCommandOneOnefiveUntitledDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneOnefiveByAgentDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneOnesixExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOnesevenExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOneeightExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOnenineExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwofiveTextMax = 90

export const hogsV1CommandsBodyCommandsItemCommandOneTwofiveInsightShortIdMax = 12

export const hogsV1CommandsBodyCommandsItemCommandOneTwosixInsightShortIdMax = 12

export const hogsV1CommandsBodyCommandsItemCommandOneTwosevenTextMax = 90

export const hogsV1CommandsBodyCommandsItemCommandOneTwosevenInsightShortIdMax = 12

export const hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectAllowTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectAskTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectDenyTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneFouroneByAgentDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneFoursevenQueueDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneFoureightTextMax = 32000

export const hogsV1CommandsBodyCommandsItemCommandOneFiveoneRoutineOneEnabledDefault = true
export const hogsV1CommandsBodyCommandsItemSteerDefault = false

export const HogsV1CommandsBody = /* @__PURE__ */ zod.object({
    commands: zod
        .array(
            zod.object({
                id: zod.uuid().describe('Command ID. Reuse it when you retry the same command.'),
                topic: zod.uuid().describe('Hog the command changes.'),
                command: zod
                    .union([
                        zod
                            .object({
                                name: zod.string().describe('Hog name.'),
                                mission: zod
                                    .string()
                                    .describe('First chat message. An ongoing mission can be saved from chat.'),
                                weekly_usd: zod
                                    .number()
                                    .min(1)
                                    .nullish()
                                    .describe('Weekly limit of at least $1. Null means no limit.'),
                                kind: zod.enum(['CreateTopic']).describe('Command kind.'),
                            })
                            .describe('Create the Hog and send an optional first chat message.'),
                        zod
                            .object({
                                name: zod.string().describe('Hog name.'),
                                mission: zod
                                    .string()
                                    .describe('The draft first message. Send it separately with a Chat command.'),
                                weekly_usd: zod
                                    .number()
                                    .min(1)
                                    .nullish()
                                    .describe('Weekly limit of at least $1. Null means no limit.'),
                                kind: zod.enum(['CreateTopicWithoutSort']).describe('Command kind.'),
                            })
                            .describe('Create the Hog without starting a conversation.'),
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
                                        hedgehog: zod
                                            .string()
                                            .describe("Portrait name, such as 'classic' or 'wizard'."),
                                        color: zod.string().describe("Background color name, such as 'ink' or 'teal'."),
                                    })
                                    .describe('New icon.'),
                                kind: zod.enum(['SetTopicIcon']).describe('Command kind.'),
                            })
                            .describe('Change the portrait and color.'),
                        zod
                            .object({
                                kind: zod.enum(['ArchiveTopic']).describe('Command kind.'),
                            })
                            .describe('Archive the Hog and stop its work.'),
                        zod
                            .object({
                                kind: zod.enum(['UnarchiveTopic']).describe('Command kind.'),
                            })
                            .describe('Restore an archived Hog.'),
                        zod
                            .object({
                                kind: zod.enum(['DeleteTopic']).describe('Command kind.'),
                            })
                            .describe('Delete the Hog and stop its work.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to delete.'),
                                kind: zod.enum(['DeleteTask']).describe('Command kind.'),
                            })
                            .describe('Delete a task.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread to archive.'),
                                kind: zod.enum(['ArchiveThread']).describe('Command kind.'),
                            })
                            .describe('Archive an inbox item.'),
                        zod
                            .object({
                                kind: zod.enum(['MarkVisited']).describe('Command kind.'),
                            })
                            .describe('Record the current server time as your visit to this Hog.'),
                        zod
                            .object({
                                path: zod.string().describe('Path of the file.'),
                                kind: zod.enum(['DeleteFile']).describe('Command kind.'),
                            })
                            .describe('Delete a file.'),
                        zod
                            .object({
                                fact: zod.uuid().describe('Fact to restore.'),
                                kind: zod.enum(['RestoreFact']).describe('Command kind.'),
                            })
                            .describe('Restore a removed fact.'),
                        zod
                            .object({
                                rule: zod.uuid().describe('Rule to restore.'),
                                kind: zod.enum(['RestoreRule']).describe('Command kind.'),
                            })
                            .describe('Restore a removed rule.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Report thread.'),
                                outcome: zod
                                    .union([
                                        zod
                                            .enum(['Resolved', 'Dismissed'])
                                            .describe('\* `Resolved` - Resolved\n\* `Dismissed` - Dismissed'),
                                        zod.null(),
                                    ])
                                    .describe(
                                        'Verdict, or null to reopen.\n\n\* `Resolved` - Resolved\n\* `Dismissed` - Dismissed'
                                    ),
                                reason: zod.string().describe('Why.'),
                                kind: zod.enum(['SetReportVerdict']).describe('Command kind.'),
                            })
                            .describe('Resolve, dismiss or reopen an agent report.'),
                        zod
                            .object({
                                start: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefiveStartDefault)
                                    .describe('Start the task now.'),
                                id: zod.uuid().describe('Task ID. Generate a new one.'),
                                title: zod.string().describe('Task title.'),
                                model: zod.string().nullish().describe('Model for the task.'),
                                reasoning_effort: zod.string().nullish().describe('Reasoning effort for the task.'),
                                instructions: zod.string().nullish().describe('Brief for the agent.'),
                                billing: zod.string().nullish().describe('Billing for the task.'),
                                untitled: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefiveUntitledDefault)
                                    .describe('Let the agent name the task.'),
                                by_agent: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefiveByAgentDefault)
                                    .describe('Whether the agent added the task.'),
                                kind: zod.enum(['AddConfiguredTask']).describe('Command kind.'),
                            })
                            .describe('Add a task, and start it unless start is false.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread with the question.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnesixExpectedReviewMin)
                                    .nullish()
                                    .describe('Review version from the thread.'),
                                suggestion: zod
                                    .union([
                                        zod.enum(['AnswerInChat', 'Investigate', 'Leave']),
                                        zod.object({
                                            SortAgain: zod
                                                .object({
                                                    message: zod.uuid(),
                                                })
                                                .optional(),
                                            DraftReply: zod
                                                .object({
                                                    draft: zod.string(),
                                                    task_title: zod.string(),
                                                })
                                                .optional(),
                                            MakeTask: zod
                                                .object({
                                                    title: zod.string(),
                                                })
                                                .optional(),
                                            GoalProposal: zod.uuid().optional(),
                                            AcceptEvidence: zod
                                                .object({
                                                    message: zod.uuid(),
                                                    task: zod.union([zod.uuid(), zod.null()]).optional(),
                                                    fact: zod.union([zod.string(), zod.null()]).optional(),
                                                })
                                                .optional(),
                                            LinkRepository: zod
                                                .object({
                                                    repository: zod.string(),
                                                    previous: zod.union([zod.uuid(), zod.null()]).optional(),
                                                })
                                                .optional(),
                                            ChooseFileRevision: zod
                                                .object({
                                                    path: zod.string(),
                                                    current: zod.number(),
                                                    candidate: zod.number(),
                                                    use_candidate: zod.boolean(),
                                                })
                                                .optional(),
                                            ResolveFacts: zod
                                                .object({
                                                    changed: zod.uuid(),
                                                    other: zod.uuid(),
                                                    resolution: zod.enum([
                                                        'KeepChanged',
                                                        'KeepExisting',
                                                        'KeepBoth',
                                                        'KeepDependent',
                                                        'RetireDependent',
                                                    ]),
                                                })
                                                .optional(),
                                        }),
                                    ])
                                    .describe('The chosen suggestion.'),
                                task_id: zod
                                    .uuid()
                                    .describe('ID for a task the answer may create. Generate a new one.'),
                                kind: zod.enum(['Answer']).describe('Command kind.'),
                            })
                            .describe('Answer an open question with one of its suggestions.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to approve.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnesevenExpectedReviewMin)
                                    .nullish()
                                    .describe('Review version from the task. A stale version is rejected.'),
                                edited_draft: zod
                                    .string()
                                    .nullish()
                                    .describe("Edited draft to send instead of the agent's draft."),
                                always: zod.boolean().describe('Also add a rule that allows this kind of action.'),
                                rule_id: zod
                                    .uuid()
                                    .describe('ID for the permission set by Always allow. Generate a new one.'),
                                kind: zod.enum(['Approve']).describe('Command kind.'),
                            })
                            .describe('Approve the action a task waits on.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to decline.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOneeightExpectedReviewMin)
                                    .describe('Review version from the task.'),
                                kind: zod.enum(['DeclineFollowUp']).describe('Command kind.'),
                            })
                            .describe('Decline a follow-up task.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to send back.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnenineExpectedReviewMin)
                                    .nullish()
                                    .describe('Review version from the task. A stale version is rejected.'),
                                note: zod.string().describe('What to change.'),
                                kind: zod.enum(['SendBack']).describe('Command kind.'),
                            })
                            .describe('Send a task back to the agent with a note.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to stop.'),
                                kind: zod.enum(['CancelRun']).describe('Command kind.'),
                            })
                            .describe('Stop the run of a task.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to move.'),
                                column: zod
                                    .enum(['Todo', 'InProgress', 'NeedsYou', 'Done'])
                                    .describe(
                                        '\* `Todo` - To do\n\* `InProgress` - In progress\n\* `NeedsYou` - Needs you\n\* `Done` - Done'
                                    )
                                    .describe(
                                        'Target column.\n\n\* `Todo` - To do\n\* `InProgress` - In progress\n\* `NeedsYou` - Needs you\n\* `Done` - Done'
                                    ),
                                kind: zod.enum(['MoveTask']).describe('Command kind.'),
                            })
                            .describe('Move a task to another column.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to start.'),
                                kind: zod.enum(['StartTask']).describe('Command kind.'),
                            })
                            .describe('Start a queued task.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to start.'),
                                message: zod.string().describe('Input for the agent.'),
                                model: zod.string().nullish().describe('Model for the run.'),
                                kind: zod.enum(['StartTaskWithInput']).describe('Command kind.'),
                            })
                            .describe('Start a task with extra input from the person.'),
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
                                    .describe(
                                        'Mission the person edited. A different current mission rejects the change.'
                                    ),
                                kind: zod.enum(['SetMission']).describe('Command kind.'),
                            })
                            .describe('Change the mission.'),
                        zod
                            .object({
                                text: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwofiveTextMax)
                                    .describe('One clause describing the goal, without numbers.'),
                                role: zod
                                    .enum(['primary', 'secondary'])
                                    .describe('\* `primary` - Primary\n\* `secondary` - Secondary')
                                    .describe(
                                        'Primary or secondary goal.\n\n\* `primary` - Primary\n\* `secondary` - Secondary'
                                    ),
                                better_when: zod
                                    .enum(['up', 'down'])
                                    .describe('\* `up` - Higher is better\n\* `down` - Lower is better')
                                    .describe(
                                        'Which direction is better.\n\n\* `up` - Higher is better\n\* `down` - Lower is better'
                                    ),
                                insight_short_id: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwofiveInsightShortIdMax)
                                    .describe('Short ID of a saved insight in the project.'),
                                period: zod
                                    .union([
                                        zod
                                            .enum(['day', 'week', 'month'])
                                            .describe('\* `day` - Day\n\* `week` - Week\n\* `month` - Month'),
                                        zod.null(),
                                    ])
                                    .optional()
                                    .describe(
                                        'Period requested by the person.\n\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
                                    ),
                                kind: zod.enum(['AddGoal']).describe('Command kind.'),
                            })
                            .describe('Add a goal measured by a saved insight.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                insight_short_id: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwosixInsightShortIdMax)
                                    .describe('Short ID of a saved insight in the project.'),
                                kind: zod.enum(['SetGoalInsight']).describe('Command kind.'),
                            })
                            .describe('Link a saved insight to an existing goal.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                text: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwosevenTextMax)
                                    .describe('One clause describing the goal, without numbers.'),
                                insight_short_id: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwosevenInsightShortIdMax)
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
                                goal: zod.uuid().describe('Goal ID.'),
                                kind: zod.enum(['DismissGoalRhythm']).describe('Command kind.'),
                            })
                            .describe('Dismiss the current rhythm suggestion.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                better_when: zod
                                    .enum(['up', 'down'])
                                    .describe('\* `up` - Higher is better\n\* `down` - Lower is better'),
                                kind: zod.enum(['SetGoalDirection']).describe('Command kind.'),
                            })
                            .describe('Choose what counts as an improvement for a goal.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                role: zod
                                    .enum(['primary', 'secondary'])
                                    .describe('\* `primary` - Primary\n\* `secondary` - Secondary')
                                    .describe(
                                        'The role for this goal.\n\n\* `primary` - Primary\n\* `secondary` - Secondary'
                                    ),
                                kind: zod.enum(['SetGoalRole']).describe('Command kind.'),
                            })
                            .describe('Promote a goal and demote the previous primary.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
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
                                proposal: zod.uuid().describe('Proposal ID.'),
                                kind: zod.enum(['ApproveProposal']).describe('Command kind.'),
                            })
                            .describe('Approve a proposal and start its task.'),
                        zod
                            .object({
                                proposal: zod.uuid().describe('Proposal ID.'),
                                kind: zod.enum(['DeclineProposal']).describe('Command kind.'),
                            })
                            .describe('Decline a proposal.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                kind: zod.enum(['AcceptGoalBaseline']).describe('Command kind.'),
                            })
                            .describe('Use recent complete periods to learn a new normal range.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                promote: zod.uuid().nullish().describe('Secondary goal to promote.'),
                                kind: zod.enum(['RemoveGoal']).describe('Command kind.'),
                            })
                            .describe('Remove a goal and promote a replacement if needed.'),
                        zod
                            .object({
                                key: zod.string().describe('Stable permission key from the Hog.'),
                                value: zod
                                    .enum(['Allow', 'Ask', 'Deny'])
                                    .describe('\* `Allow` - Allow\n\* `Ask` - Ask\n\* `Deny` - Deny')
                                    .describe(
                                        'New permission value.\n\n\* `Allow` - Allow\n\* `Ask` - Ask\n\* `Deny` - Deny'
                                    ),
                                detail: zod
                                    .array(zod.string())
                                    .optional()
                                    .describe('Linked repository names for a repository limit.'),
                                kind: zod.enum(['SetPermission']).describe('Command kind.'),
                            })
                            .describe('Set one permission.'),
                        zod
                            .object({
                                posthog_changes: zod
                                    .enum(['ask_first', 'allow_all'])
                                    .describe('\* `ask_first` - ask_first\n\* `allow_all` - allow_all')
                                    .describe(
                                        'The PostHog changes setting.\n\n\* `ask_first` - ask_first\n\* `allow_all` - allow_all'
                                    ),
                                kind: zod.enum(['SetPostHogChanges']).describe('Command kind.'),
                            })
                            .describe('Choose when the Hog must ask about PostHog changes.'),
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
                        zod
                            .object({
                                rule: zod
                                    .object({
                                        id: zod.uuid().describe('Rule ID.'),
                                        text: zod.string().describe("The rule, in the person's words."),
                                        effect: zod
                                            .object({
                                                Allow: zod
                                                    .union([
                                                        zod.enum([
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectAllowTwoRegExp
                                                            ),
                                                    ])
                                                    .optional(),
                                                Ask: zod
                                                    .union([
                                                        zod.enum([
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectAskTwoRegExp
                                                            ),
                                                    ])
                                                    .optional(),
                                                Deny: zod
                                                    .union([
                                                        zod.enum([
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreenineRuleOneEffectDenyTwoRegExp
                                                            ),
                                                    ])
                                                    .optional(),
                                            })
                                            .describe('Allow, Ask, or Deny for an action Hogs can enforce.'),
                                        from_task: zod
                                            .uuid()
                                            .nullable()
                                            .describe('Task whose approval set the permission.'),
                                        created_at: zod.iso
                                            .datetime({ offset: true })
                                            .describe('When the permission was set.'),
                                    })
                                    .describe('The rule.'),
                                kind: zod.enum(['AddRule']).describe('Command kind.'),
                            })
                            .describe('Add a rule.'),
                        zod
                            .object({
                                rule: zod.uuid().describe('Rule to remove.'),
                                kind: zod.enum(['RemoveRule']).describe('Command kind.'),
                            })
                            .describe('Remove a rule.'),
                        zod
                            .object({
                                source: zod
                                    .object({
                                        id: zod.uuid().describe('Source link ID. Generate a new one.'),
                                        connection: zod
                                            .string()
                                            .describe(
                                                "Connection that owns the source, such as 'posthog' or 'github'."
                                            ),
                                        kind: zod
                                            .string()
                                            .describe("Kind of source, such as 'dashboard' or 'repository'."),
                                        key: zod.string().describe('Identifier of the source in its connection.'),
                                        label: zod.string().describe('Display name of the source.'),
                                    })
                                    .describe('The source.'),
                                by_agent: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneFouroneByAgentDefault)
                                    .describe('Whether the agent linked the source.'),
                                kind: zod.enum(['AddContextSource']).describe('Command kind.'),
                            })
                            .describe('Link a source.'),
                        zod
                            .object({
                                source: zod.uuid().describe('Source link to remove.'),
                                kind: zod.enum(['RemoveContextSource']).describe('Command kind.'),
                            })
                            .describe('Unlink a source.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread ID for the report.'),
                                message: zod.uuid().describe('Message ID for the report.'),
                                report_id: zod.string().describe('Report ID in its provider.'),
                                title: zod.string().describe('Report title.'),
                                summary: zod.string().describe('Report summary.'),
                                url: zod.string().describe('Link to the report.'),
                                at: zod.iso.datetime({ offset: true }).describe('When the report was filed.'),
                                kind: zod.enum(['ReceiveReport']).describe('Command kind.'),
                            })
                            .describe('File a report in the inbox.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread to mark.'),
                                kind: zod.enum(['MarkSeen']).describe('Command kind.'),
                            })
                            .describe('Mark a thread as seen.'),
                        zod
                            .object({
                                fact: zod
                                    .object({
                                        id: zod.uuid().describe('Fact ID.'),
                                        text: zod.string().describe('The fact, as one sentence.'),
                                        provenance: zod
                                            .object({
                                                author: zod
                                                    .string()
                                                    .describe("Who stated the fact, such as 'You' or 'Topic agent'."),
                                                via: zod
                                                    .string()
                                                    .describe(
                                                        "Channel the fact came from, such as 'user', 'chat' or a connection name."
                                                    ),
                                                at: zod.iso
                                                    .datetime({ offset: true })
                                                    .describe('When the fact was stated.'),
                                                fact_origin: zod
                                                    .enum(['owner_said', 'data'])
                                                    .describe(
                                                        '\* `owner_said` - Stated by the owner\n\* `data` - Found in data'
                                                    )
                                                    .optional()
                                                    .describe(
                                                        'Where the fact came from.\n\n\* `owner_said` - Stated by the owner\n\* `data` - Found in data'
                                                    ),
                                                thread: zod
                                                    .uuid()
                                                    .nullish()
                                                    .describe('Conversation thread the fact came from.'),
                                                source: zod
                                                    .object({
                                                        url: zod
                                                            .string()
                                                            .describe(
                                                                'Link to the evidence, or empty for a named source.'
                                                            ),
                                                        label: zod
                                                            .string()
                                                            .describe('Display name for the evidence link.'),
                                                        message_id: zod
                                                            .uuid()
                                                            .optional()
                                                            .describe('Owner message that supplied the fact.'),
                                                    })
                                                    .optional()
                                                    .describe('Evidence link, when the agent attached one.'),
                                            })
                                            .describe('Who stated the fact, where and when.'),
                                        superseded_by: zod
                                            .uuid()
                                            .nullable()
                                            .describe('ID of the newer fact that replaces this one.'),
                                        invalidated_by: zod
                                            .uuid()
                                            .nullish()
                                            .describe('ID of the fact that made this one false.'),
                                        withdrawn_at: zod.iso
                                            .datetime({ offset: true })
                                            .nullish()
                                            .describe('When the fact was withdrawn.'),
                                    })
                                    .describe('The fact.'),
                                kind: zod.enum(['AddFact']).describe('Command kind.'),
                            })
                            .describe('Add a fact.'),
                        zod
                            .object({
                                fact: zod.uuid().describe('Fact to remove.'),
                                kind: zod.enum(['RemoveFact']).describe('Command kind.'),
                            })
                            .describe('Remove a fact.'),
                        zod
                            .object({
                                message_id: zod.uuid().describe('Message ID. Generate a new one.'),
                                text: zod.string().describe('Message text, from 1 to 32000 characters.'),
                                task_id: zod.uuid().describe('ID for the chat answer task. Generate a new one.'),
                                queue: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneFoursevenQueueDefault)
                                    .describe('Queue the message behind the running reply.'),
                                need_id: zod
                                    .uuid()
                                    .optional()
                                    .describe('Reply to this card directly without a model turn.'),
                                kind: zod.enum(['Chat']).describe('Command kind.'),
                            })
                            .describe('Send a chat message.'),
                        zod
                            .object({
                                need_id: zod.uuid().describe('Card ID.'),
                                option: zod.string().describe('ID of the selected option.'),
                                text: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneFoureightTextMax)
                                    .optional()
                                    .describe('Answer, note, edited draft, or repository name.'),
                                model: zod.string().optional().describe('Available model selected for a retry.'),
                                weekly_usd: zod
                                    .number()
                                    .optional()
                                    .describe('New weekly budget, where the choice asks for it.'),
                                kind: zod.enum(['ResolveNeed']).describe('Command kind.'),
                            })
                            .describe('Answer an item in the main chat timeline.'),
                        zod
                            .object({
                                need_id: zod.uuid().describe('Card ID.'),
                                kind: zod.enum(['DeferNeed']).describe('Command kind.'),
                            })
                            .describe('Move an open request to the end of the queue.'),
                        zod
                            .object({
                                task: zod
                                    .uuid()
                                    .optional()
                                    .describe('Task to stop, or omit to stop active work in the Hog.'),
                                kind: zod.enum(['StopWork']).describe('Command kind.'),
                            })
                            .describe('Stop the current work or stop a specific board task.'),
                        zod
                            .object({
                                routine: zod
                                    .object({
                                        id: zod.string().describe('Routine ID.'),
                                        name: zod.string().describe('Display name of the routine.'),
                                        trigger: zod.string().describe('When the routine runs.'),
                                        backend: zod
                                            .string()
                                            .describe("System that runs the routine. Only 'posthog' is accepted."),
                                        external_id: zod.string().describe('ID of the routine in its backend.'),
                                        enabled: zod
                                            .boolean()
                                            .default(
                                                hogsV1CommandsBodyCommandsItemCommandOneFiveoneRoutineOneEnabledDefault
                                            )
                                            .describe('Whether the routine runs on its trigger.'),
                                    })
                                    .describe('The routine.'),
                                kind: zod.enum(['SetRoutine']).describe('Command kind.'),
                            })
                            .describe('Link or update a routine.'),
                    ])
                    .describe('The change, tagged by kind.'),
                steer: zod
                    .boolean()
                    .default(hogsV1CommandsBodyCommandsItemSteerDefault)
                    .describe(
                        'For a Chat command sent while the Hog is answering: deliver it to the running reply now instead of waiting for the reply to finish.'
                    ),
            })
        )
        .describe('Commands to apply, in order.'),
})

/**
 * @summary Choose the chat model
 */
export const hogsV1ModelsChooseBodyModelMax = 255

export const hogsV1ModelsChooseBodyEffortMax = 255

export const HogsV1ModelsChooseBody = /* @__PURE__ */ zod.object({
    model: zod
        .string()
        .max(hogsV1ModelsChooseBodyModelMax)
        .nullish()
        .describe('Model to use, or null for the default.'),
    billing: zod
        .union([
            zod
                .enum(['posthog-gateway', 'own-subscription'])
                .describe('\* `posthog-gateway` - PostHog credits\n\* `own-subscription` - Own subscription'),
            zod.null(),
        ])
        .optional()
        .describe(
            'How to bill the chat, or null for PostHog credits.\n\n\* `posthog-gateway` - PostHog credits\n\* `own-subscription` - Own subscription'
        ),
    effort: zod
        .string()
        .max(hogsV1ModelsChooseBodyEffortMax)
        .nullish()
        .describe('Reasoning effort, or null for the default.'),
})

/**
 * @summary Send a follow-up to a task
 */
export const hogsV1TaskMessageBodyTextMax = 32000

export const hogsV1TaskMessageBodyModelMax = 255

export const HogsV1TaskMessageBody = /* @__PURE__ */ zod.object({
    id: zod.uuid().optional().describe('Message ID for safely retrying a follow-up.'),
    text: zod.string().max(hogsV1TaskMessageBodyTextMax).describe('Follow-up message for the task.'),
    model: zod.string().max(hogsV1TaskMessageBodyModelMax).nullish().describe('Model for a new run of the task.'),
})
