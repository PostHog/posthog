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

export const HogsTopicsAddContextBody = /* @__PURE__ */ zod.object({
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

export const hogsTopicsCreateScoutBodyCronMax = 100

export const HogsTopicsCreateScoutBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(hogsTopicsCreateScoutBodyNameMax),
    instructions: zod.string().max(hogsTopicsCreateScoutBodyInstructionsMax),
    cron: zod
        .string()
        .max(hogsTopicsCreateScoutBodyCronMax)
        .optional()
        .describe("Optional five-field schedule in the project's timezone. Defaults to the native scout cadence."),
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

export const hogsTopicsAnswerTaskBodyRequestIdMax = 200

export const hogsTopicsAnswerTaskBodyAnswerMax = 16000

export const HogsTopicsAnswerTaskBody = /* @__PURE__ */ zod.object({
    request_id: zod
        .string()
        .max(hogsTopicsAnswerTaskBodyRequestIdMax)
        .describe(
            "A stable ID for this answer, reused when retrying. Any text up to 200 characters, such as a UUID or a short name like 'signups-report-1'."
        ),
    item_id: zod.uuid().describe('The board item asking for input.'),
    question_run_id: zod.uuid().describe('The run ID that asked the question.'),
    answer: zod.string().max(hogsTopicsAnswerTaskBodyAnswerMax).describe("The person's answer to the child task."),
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

/**
 * Apply up to 64 commands in order. Reuse a command ID to retry it; an applied ID is not applied twice.
 * @summary Apply Hog commands
 */

export const hogsV1CommandsBodyCommandsItemCommandOneOnefourStartDefault = true
export const hogsV1CommandsBodyCommandsItemCommandOneOnefourUntitledDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneOnefourByAgentDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneOnefiveExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOnesixExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOnesevenExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneOneeightExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwofourTextMax = 500

export const hogsV1CommandsBodyCommandsItemCommandOneTwofourBetterWhenDefault = `up`
export const hogsV1CommandsBodyCommandsItemCommandOneTwofourInsightShortIdMax = 12

export const hogsV1CommandsBodyCommandsItemCommandOneTwofiveInsightShortIdMax = 12

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneGoalsItemMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneGoalsMax = 3

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneSourcesItemMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneSourcesMax = 5

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneFactsItemMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneFactsMax = 5

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneScoutsItemMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneScoutsMax = 2

export const hogsV1CommandsBodyCommandsItemCommandOneTwonineExpectedReviewMin = 0

export const hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectAllowTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectAskTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectDenyTwoRegExp = new RegExp(
    '^[a-z0-9][a-z0-9_-]{0,69}-reply$'
)
export const hogsV1CommandsBodyCommandsItemCommandOneThreethreeByAgentDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneThreenineQueueDefault = false
export const hogsV1CommandsBodyCommandsItemCommandOneFourzeroRoutineOneEnabledDefault = true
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
                                mission: zod.string().describe('What the Hog works toward.'),
                                weekly_usd: zod
                                    .number()
                                    .min(1)
                                    .nullish()
                                    .describe('Weekly limit of at least $1. Null means no limit.'),
                                kind: zod.enum(['CreateTopic']).describe('Command kind.'),
                            })
                            .describe('Create the Hog and post its mission as the first chat message.'),
                        zod
                            .object({
                                name: zod.string().describe('Hog name.'),
                                mission: zod.string().describe('What the Hog works toward.'),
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
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefourStartDefault)
                                    .describe('Start the task now.'),
                                id: zod.uuid().describe('Task ID. Generate a new one.'),
                                title: zod.string().describe('Task title.'),
                                model: zod.string().nullish().describe('Model for the task.'),
                                reasoning_effort: zod.string().nullish().describe('Reasoning effort for the task.'),
                                instructions: zod.string().nullish().describe('Brief for the agent.'),
                                billing: zod.string().nullish().describe('Billing for the task.'),
                                untitled: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefourUntitledDefault)
                                    .describe('Let the agent name the task.'),
                                by_agent: zod
                                    .boolean()
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneOnefourByAgentDefault)
                                    .describe('Whether the agent added the task.'),
                                kind: zod.enum(['AddConfiguredTask']).describe('Command kind.'),
                            })
                            .describe('Add a task, and start it unless start is false.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread with the question.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnefiveExpectedReviewMin)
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
                                            Setup: zod
                                                .object({
                                                    goals: zod.array(
                                                        zod.object({
                                                            text: zod.string(),
                                                            insight: zod.object({
                                                                short_id: zod.string(),
                                                                name: zod.string(),
                                                            }),
                                                            better_when: zod.enum(['up', 'down']).optional(),
                                                        })
                                                    ),
                                                    sources: zod.array(
                                                        zod.object({
                                                            connection: zod.string(),
                                                            kind: zod.string(),
                                                            key: zod.string(),
                                                            label: zod.string(),
                                                        })
                                                    ),
                                                    facts: zod.array(
                                                        zod.object({
                                                            text: zod.string(),
                                                            source_label: zod.string(),
                                                            source_url: zod.string(),
                                                        })
                                                    ),
                                                    scouts: zod.array(
                                                        zod.object({
                                                            name: zod.string(),
                                                            instructions: zod.string(),
                                                        })
                                                    ),
                                                    summary: zod.string(),
                                                })
                                                .optional(),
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
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnesixExpectedReviewMin)
                                    .nullish()
                                    .describe('Review version from the task. A stale version is rejected.'),
                                edited_draft: zod
                                    .string()
                                    .nullish()
                                    .describe("Edited draft to send instead of the agent's draft."),
                                always: zod.boolean().describe('Also add a rule that allows this kind of action.'),
                                rule_id: zod
                                    .uuid()
                                    .describe('ID for the rule that always creates. Generate a new one.'),
                                kind: zod.enum(['Approve']).describe('Command kind.'),
                            })
                            .describe('Approve the action a task waits on.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to decline.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOnesevenExpectedReviewMin)
                                    .describe('Review version from the task.'),
                                kind: zod.enum(['DeclineFollowUp']).describe('Command kind.'),
                            })
                            .describe('Decline a follow-up task.'),
                        zod
                            .object({
                                task: zod.uuid().describe('Task to send back.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneOneeightExpectedReviewMin)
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
                                mission: zod.string().describe('New mission.'),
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
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwofourTextMax)
                                    .describe('What the goal asks for.'),
                                better_when: zod
                                    .enum(['up', 'down'])
                                    .describe('\* `up` - Higher is better\n\* `down` - Lower is better')
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneTwofourBetterWhenDefault),
                                insight_short_id: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwofourInsightShortIdMax)
                                    .describe('Short ID of a saved insight in the project.'),
                                kind: zod.enum(['AddGoal']).describe('Command kind.'),
                            })
                            .describe('Add a goal measured by a saved insight.'),
                        zod
                            .object({
                                goal: zod.uuid().describe('Goal ID.'),
                                insight_short_id: zod
                                    .string()
                                    .max(hogsV1CommandsBodyCommandsItemCommandOneTwofiveInsightShortIdMax)
                                    .describe('Short ID of a saved insight in the project.'),
                                kind: zod.enum(['SetGoalInsight']).describe('Command kind.'),
                            })
                            .describe('Link a saved insight to an existing goal.'),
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
                                kind: zod.enum(['RemoveGoal']).describe('Command kind.'),
                            })
                            .describe('Remove a goal.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread with the proposed setup.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneTwoeightExpectedReviewMin)
                                    .describe('Review version from the thread.'),
                                accepted: zod
                                    .object({
                                        goals: zod
                                            .array(
                                                zod
                                                    .number()
                                                    .min(
                                                        hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneGoalsItemMin
                                                    )
                                            )
                                            .max(hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneGoalsMax)
                                            .describe('Selected goal indices.'),
                                        sources: zod
                                            .array(
                                                zod
                                                    .number()
                                                    .min(
                                                        hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneSourcesItemMin
                                                    )
                                            )
                                            .max(hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneSourcesMax)
                                            .describe('Selected source indices.'),
                                        facts: zod
                                            .array(
                                                zod
                                                    .number()
                                                    .min(
                                                        hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneFactsItemMin
                                                    )
                                            )
                                            .max(hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneFactsMax)
                                            .describe('Selected fact indices.'),
                                        scouts: zod
                                            .array(
                                                zod
                                                    .number()
                                                    .min(
                                                        hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneScoutsItemMin
                                                    )
                                            )
                                            .max(hogsV1CommandsBodyCommandsItemCommandOneTwoeightAcceptedOneScoutsMax)
                                            .describe('Selected scout indices.'),
                                    })
                                    .describe('Selected zero-based indices for each group.'),
                                kind: zod.enum(['ApproveSetup']).describe('Command kind.'),
                            })
                            .describe('Apply the selected items from the current proposal.'),
                        zod
                            .object({
                                thread: zod.uuid().describe('Thread with the proposed setup.'),
                                expected_review: zod
                                    .number()
                                    .min(hogsV1CommandsBodyCommandsItemCommandOneTwonineExpectedReviewMin)
                                    .describe('Review version from the thread.'),
                                kind: zod.enum(['DismissSetup']).describe('Command kind.'),
                            })
                            .describe('Close the proposed setup without applying it.'),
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectAllowTwoRegExp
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectAskTwoRegExp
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
                                                        ]),
                                                        zod
                                                            .string()
                                                            .regex(
                                                                hogsV1CommandsBodyCommandsItemCommandOneThreeoneRuleOneEffectDenyTwoRegExp
                                                            ),
                                                    ])
                                                    .optional(),
                                            })
                                            .describe('Allow, Ask, or Deny for an action Hogs can enforce.'),
                                        from_task: zod
                                            .uuid()
                                            .nullable()
                                            .describe('Task whose approval created the rule.'),
                                        created_at: zod.iso
                                            .datetime({ offset: true })
                                            .describe('When the rule was added.'),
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
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneThreethreeByAgentDefault)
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
                                                        "Channel the fact came from, such as 'user', 'topic chat' or a connection name."
                                                    ),
                                                at: zod.iso
                                                    .datetime({ offset: true })
                                                    .describe('When the fact was stated.'),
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
                                    .default(hogsV1CommandsBodyCommandsItemCommandOneThreenineQueueDefault)
                                    .describe('Queue the message behind the running reply.'),
                                kind: zod.enum(['Chat']).describe('Command kind.'),
                            })
                            .describe('Send a chat message.'),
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
                                                hogsV1CommandsBodyCommandsItemCommandOneFourzeroRoutineOneEnabledDefault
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
    text: zod.string().max(hogsV1TaskMessageBodyTextMax).describe('Follow-up message for the task.'),
    model: zod.string().max(hogsV1TaskMessageBodyModelMax).nullish().describe('Model for a new run of the task.'),
})
